"""Oriane adapter (2026-12-21): the customer's own Oriane workspace (search over public
Instagram, TikTok and YouTube posts and creators), connected with their own API key. Built on
app/adapters/keyed.py: the key is pasted on a RouterGrowth page, sealed (app/keyvault.py) and
used here as a Bearer token against https://connect.oriane.xyz/rest. Oriane bills each search
to the customer's own workspace; every call here is free.

  oriane.accounts  → every Oriane connection the workspace holds. Free.
  oriane.account   → a link to the page where the key is pasted, the connection's status, or
                     its removal (which deletes the stored key).
  oriane.contents  → POST /contents/search: indexed posts, reels, shorts and videos whose
                     transcript, on-screen text or caption holds the query.
  oriane.profiles  → POST /profiles/search: indexed creators by words in their bio or name,
                     or one account by its handle."""

import re

from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Secret, parse_json
from .connected_app import data, items, limit, text
from . import keyed
from .keyed import KeyedApp

KIND = "oriane_account"
CALL_USD = 0.0
DEFAULT_ROWS = 10
MAX_ROWS = 100
MAX_QUERY = 200

ENDPOINTS: dict[str, list[str]] = {
    "oriane.accounts": [],
    "oriane.account": ["/workspace"],
    "oriane.contents": ["/contents/search"],
    "oriane.profiles": ["/profiles/search"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"oriane.contents": DEFAULT_ROWS, "oriane.profiles": DEFAULT_ROWS}

READS = frozenset({("GET", "/workspace"), ("POST", "/contents/search"), ("POST", "/profiles/search")})
PLATFORMS = ("instagram", "tiktok", "youtube")
SORTS = {"recent": "publishedAt:desc", "views": "viewsCount:desc", "engagement": "interactionsCount:desc"}
CONTENT_ANGLES = {"spoken": "transcript", "on_screen": "onScreenText", "caption": "caption"}
PROFILE_FIELDS = ("bio", "displayName")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def cut(value, most: int = 300) -> str:
    return str(value if value is not None else "")[:most]


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def choice(payload: dict, field: str, allowed) -> str:
    value = text(payload, field, 40).lower()
    if value and value not in allowed:
        raise err("invalid_request", f"{field} must be one of: {', '.join(allowed)}.")
    return value


def at_least(payload: dict, field: str) -> int | None:
    value = payload.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise err("invalid_request", f"{field} must be a whole number, 0 or more.")
    return value


def day(payload: dict, field: str) -> str:
    value = text(payload, field, 10)
    if value and not DAY.match(value):
        raise err("invalid_request", f"{field} must be a date such as 2026-12-01.")
    return value


def content_url(row: dict) -> str:
    platform, post, handle = row.get("platform"), cut(row.get("platformId"), 80), cut(row.get("profileHandle"), 100)
    if not post:
        return ""
    if platform == "instagram":
        return f"https://www.instagram.com/p/{post}/"
    if platform == "tiktok" and handle:
        return f"https://www.tiktok.com/@{handle}/{'photo' if row.get('platformType') == 'photo' else 'video'}/{post}"
    if platform == "youtube":
        return f"https://www.youtube.com/watch?v={post}"
    return ""


def profile_url(platform, handle: str) -> str:
    if not handle:
        return ""
    return {"instagram": f"https://www.instagram.com/{handle}/", "tiktok": f"https://www.tiktok.com/@{handle}",
            "youtube": f"https://www.youtube.com/@{handle}"}.get(platform, "")


def search(shared: dict, angles: list[dict]) -> dict:
    """An Oriane query: one "and" of the shared filters, or an "or" of angles that each repeat
    them (top-level filters next to an "or" would match everything they allow)."""
    if not angles:
        return {"operator": "and", "filters": shared}
    return {"operator": "or", "queries": [{**angle, "operator": "and", "filters": {**shared, **angle["filters"]}}
                                          for angle in angles]}


class OrianeAdapter(KeyedApp):
    provider_slug = "oriane"
    KIND, NS = KIND, "oriane"
    APP, USE, WHAT = "Oriane", "oriane.contents", "that search"
    KEY_WHERE = "the Oriane app, Billing, API tab (app.oriane.xyz/billing/subscription?tab=api)"
    KEY_DOES = "search social posts and creators with"
    KEY_NOTE = ("An Oriane key opens the whole Oriane workspace and its credits. RouterGrowth keeps it encrypted, uses it "
                "only to read the workspace's name and to run the searches you ask for, which Oriane bills to your "
                "workspace, and deletes it when the connection is removed. It never starts a live acquisition with it.")
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    @staticmethod
    def base_url() -> str:
        return get_settings().oriane_base_url

    @classmethod
    def probe(cls, key: Secret) -> tuple[int, dict]:
        r = keyed.send("GET", f"{cls.base_url().rstrip('/')}/workspace", headers={"Accept": "application/json"},
                       auth=cls.auth(key))
        if r.status_code != 200:
            return r.status_code, {}
        workspace = data(parse_json(r))
        return 200, {"team": cut(workspace.get("name"), 120), "team_id": cut(workspace.get("id"), 80)}

    def call(self, row: dict, method: str, path: str, body=None, query=None, headers=None) -> tuple[int, dict]:
        if (method, path) not in READS:
            raise err("invalid_request", "oriane: not a read this adapter makes.")
        code, out = super().call(row, method, path, body=body, query=query, headers=headers)
        return (200 if code == 206 else code), out

    def validate_data(self, capability: str, payload: dict) -> dict:
        out = {"platform": choice(payload, "platform", PLATFORMS), "handle": text(payload, "handle", 100).lstrip("@"),
               "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS)}
        if capability == "oriane.profiles":
            out |= {"query": text(payload, "query", MAX_QUERY), "min_followers": at_least(payload, "min_followers"),
                    "max_followers": at_least(payload, "max_followers")}
            if not out["query"] and not out["handle"]:
                raise err("invalid_request", "pass query (words in a creator's bio or name) or handle (one account).")
            return out
        return out | {"query": text(payload, "query", MAX_QUERY, required=True), "min_views": at_least(payload, "min_views"),
                      "published_after": day(payload, "published_after"),
                      "published_before": day(payload, "published_before"),
                      "sort": choice(payload, "sort", SORTS) or "recent"}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        shared: dict = {"platform": {"includes": [payload["platform"]]}} if payload["platform"] else {}
        phrase = {"includesExactly": {"values": [payload["query"]]}}
        if capability == "oriane.profiles":
            if payload["handle"]:
                shared["handle"] = {"exactMatch": {"values": [payload["handle"]]}}
            followers = {k: v for k, v in (("min", payload["min_followers"]), ("max", payload["max_followers"])) if v is not None}
            if followers:
                shared["followersCount"] = followers
            angles = [{"filters": {field: phrase}} for field in PROFILE_FIELDS] if payload["query"] else []
            code, body = self.call(row, "POST", "/profiles/search", body=search(shared, angles),
                                   query={"projection": "basic", "limit": payload["limit"], "sort": "followersCount:desc"})
            return code, (self._rows(row, body, self._profile) if code == 200 else body)
        if payload["handle"]:
            shared["profileHandle"] = {"exactMatch": {"values": [payload["handle"]]}}
        if payload["min_views"] is not None:
            shared["viewsCount"] = {"min": payload["min_views"]}
        published = {k: payload[f"published_{k}"] for k in ("after", "before") if payload[f"published_{k}"]}
        if published:
            shared["publishedAt"] = published
        angles = [{"name": name, "filters": {field: phrase}} for name, field in CONTENT_ANGLES.items()]
        code, body = self.call(row, "POST", "/contents/search", body=search(shared, angles),
                               query={"projection": "basic", "limit": payload["limit"], "sort": SORTS[payload["sort"]]})
        return code, (self._rows(row, body, self._content) if code == 200 else body)

    @staticmethod
    def _rows(row: dict, body: dict, shape) -> dict:
        answer = data(body)
        pagination = (answer.get("metadata") or {}).get("pagination") or {}
        return {"_name": row["name"], "_layer": "provider", "_rows": [shape(r) for r in items(data(answer).get("results"))],
                "_total": number(pagination.get("totalCount"))}

    @staticmethod
    def _content(r: dict) -> dict:
        return {"content_id": cut(r.get("id"), 80), "platform": cut(r.get("platform"), 20), "type": cut(r.get("platformType"), 20),
                "url": content_url(r), "handle": cut(r.get("profileHandle"), 100), "author": cut(r.get("profileDisplayName"), 200),
                "author_followers": number(r.get("profileFollowersCount")), "title": cut(r.get("title"), 500),
                "caption": cut(r.get("caption"), 5000), "hashtags": [cut(h, 100) for h in (r.get("hashtags") or [])][:50],
                "published_at": cut(r.get("publishedAt"), 40), "views": number(r.get("viewsCount")),
                "likes": number(r.get("likesCount")), "comments": number(r.get("commentsCount")),
                "shares": number(r.get("sharesCount")), "thumbnail_url": cut(r.get("thumbnailMediaUrl"), 1000),
                "matched": [cut(m, 20) for m in (r.get("matchedQueries") or [])][:3]}

    @staticmethod
    def _profile(r: dict) -> dict:
        handle = cut(r.get("handle"), 100)
        return {"profile_id": cut(r.get("id"), 80), "platform": cut(r.get("platform"), 20), "handle": handle,
                "name": cut(r.get("displayName"), 200), "followers": number(r.get("followersCount")),
                "url": profile_url(r.get("platform"), handle), "picture_url": cut(r.get("profilePictureUrl"), 1000)}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if not body.get("_rows"):
            return Outcome("no_match", billable=False, detail="nothing in Oriane's index matched")
        return Outcome("succeeded", billable=True)

    def refused(self, code: int, body: dict) -> Outcome:
        if code == 402:
            return Outcome("provider_error", billable=False,
                           detail=f"Oriane refused: {self.detail(body) or 'the workspace has too few credits left'}. Add "
                                  "credits or change plan in Oriane, or wait for the monthly renewal.")
        return super().refused(code, body)

    def normalize_data(self, capability: str, b: dict) -> dict:
        rows = b.get("_rows") or []
        key = "profiles" if capability == "oriane.profiles" else "contents"
        return {"account": b.get("_name") or "", key: rows, "count": len(rows), "total": b.get("_total")}
