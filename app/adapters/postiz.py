"""Postiz adapter (2026-12-10): the customer's own Postiz account (the social scheduler: X,
LinkedIn, Reddit, Instagram, Threads, Bluesky, YouTube, TikTok and more), connected with their
own API key. The second adapter on app/adapters/keyed.py: the key is pasted on a RouterGrowth
page, sealed (app/keyvault.py) and sent as the raw Authorization header (Postiz takes no
"Bearer" prefix) to https://api.postiz.com/public/v1. The customer pays Postiz; every call
here is free.

  postiz.accounts   → every Postiz connection the workspace holds. Free.
  postiz.account    → a link to the page where the key is pasted, the connection's status, or
                      its removal (which deletes the stored key).
  postiz.channels   → GET /integrations: the social channels connected in Postiz.
  postiz.posts      → GET /posts: the posts in a date window, with state, link and error.
  postiz.post       → GET /integrations, POST /upload-from-url per media_url, POST /posts: one
                      post or thread on one or more channels, saved as a Postiz draft (the
                      default), scheduled for a date, or published now.
  postiz.analytics  → GET /analytics/{channel} or /analytics/post/{post}: the numbers Postiz
                      keeps for a channel or one post."""

import json
import re
from datetime import datetime, timedelta, timezone

from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, RawProviderResponse, Secret, parse_json, path_id
from .connected_app import items, limit, text
from . import keyed
from .keyed import Bearer, KeyedApp

KIND = "postiz_account"
CALL_USD = 0.0
DEFAULT_ROWS = 50
MAX_ROWS = 200
MAX_CHANNELS = 20
MAX_THREAD = 25
MAX_TEXT = 20_000
MAX_MEDIA = 10
MAX_SETTINGS = 4000
MAX_WINDOW_DAYS = 366

ENDPOINTS: dict[str, list[str]] = {
    "postiz.accounts": [],
    "postiz.account": ["/is-connected", "/me"],
    "postiz.channels": ["/integrations"],
    "postiz.posts": ["/posts"],
    "postiz.post": ["/integrations", "/upload-from-url", "/posts"],
    "postiz.analytics": ["/analytics/{integration}", "/analytics/post/{postId}"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"postiz.posts": DEFAULT_ROWS}

ALLOWED = frozenset({("GET", "/is-connected"), ("GET", "/me"), ("GET", "/integrations"), ("GET", "/posts"),
                     ("POST", "/posts"), ("POST", "/upload-from-url")})
ANALYTICS = re.compile(r"^/analytics/(post/)?[A-Za-z0-9_-]{1,80}$")

MODES = ("draft", "schedule", "now")
STATES = ("queue", "published", "error", "draft")
DEFAULT_SETTINGS: dict[str, dict] = {
    "x": {"who_can_reply_post": "everyone"},
    "instagram": {"post_type": "post"},
    "instagram-standalone": {"post_type": "post"},
}
NEEDS_SETTINGS: dict[str, str] = {
    "reddit": "subreddit (a list of {value: {subreddit, title, type, url, is_flair_required, flair}})",
    "youtube": "title and type (public, private or unlisted)",
    "tiktok": "privacy_level, duet, stitch, comment, autoAddMusic, brand_content_toggle, brand_organic_toggle and "
              "content_posting_method",
    "pinterest": "board",
    "medium": "title",
    "devto": "title",
    "hashnode": "title and publication",
    "wordpress": "title",
}


def cut(value, most: int = 300) -> str:
    return str(value if value is not None else "")[:most]


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def listed(body: dict, key: str = "") -> list[dict]:
    """The rows of a Postiz answer: a bare array (parse_json keeps it under "raw") or a list
    under `key`."""
    inner = body.get("data")
    if not isinstance(inner, dict):
        return []
    return items(inner.get("raw")) or (items(inner.get(key)) if key else [])


def moment(value, field: str, zone_required: bool = False) -> datetime | None:
    """An ISO date or date-time as an aware UTC datetime; None when left out."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 40:
        raise err("invalid_request", f"{field} must be an ISO 8601 date such as 2026-12-15T09:00:00Z.")
    raw = value.strip()
    try:
        at = datetime.fromisoformat(raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw)
    except ValueError:
        raise err("invalid_request", f"{field} must be an ISO 8601 date such as 2026-12-15T09:00:00Z.") from None
    if at.tzinfo is None:
        if zone_required:
            raise err("invalid_request", f"{field} needs its time zone, so the post goes out at the hour you mean: "
                                         "end it with Z for UTC or an offset such as +01:00.")
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc)


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class PostizAdapter(KeyedApp):
    provider_slug = "postiz"
    KIND, NS = KIND, "postiz"
    APP, USE, WHAT = "Postiz", "postiz.channels", "that channel or post"
    KEY_WHERE = "Postiz, Settings, Public API (under Developers in recent versions)"
    KEY_DOES = "read and schedule posts on"
    KEY_NOTE = ("A Postiz key opens the whole Postiz account. RouterGrowth keeps it encrypted, uses it only to read your "
                "channels, posts and analytics and to create the posts you ask for, and deletes it when the connection "
                "is removed. It never deletes a post or disconnects a channel with it.")
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    @staticmethod
    def base_url() -> str:
        return get_settings().postiz_base_url

    @staticmethod
    def auth(secret: Secret):
        return Bearer(secret, prefix="")

    @classmethod
    def probe(cls, key: Secret) -> tuple[int, dict]:
        base, ask = cls.base_url().rstrip("/"), {"headers": {"Accept": "application/json"}, "auth": cls.auth(key)}
        r = keyed.send("GET", f"{base}/is-connected", **ask)
        if r.status_code != 200:
            return r.status_code, {}
        if parse_json(r).get("connected") is False:
            return 401, {}
        meta = {"team": "", "team_id": ""}
        me = keyed.send("GET", f"{base}/me", **ask)
        if me.status_code == 200:
            org = parse_json(me).get("organization")
            if isinstance(org, dict):
                meta = {"team": cut(org.get("name"), 120), "team_id": cut(org.get("id"), 80)}
        return 200, meta

    def call(self, row: dict, method: str, path: str, body=None, query=None, headers=None) -> tuple[int, dict]:
        if (method, path) not in ALLOWED and not (method == "GET" and ANALYTICS.match(path)):
            raise err("invalid_request", "postiz: not a call this adapter makes.")
        code, out = super().call(row, method, path, body=body, query=query, headers=headers)
        return (200 if 200 <= code < 300 else code), out

    def detail(self, body: dict) -> str:
        inner = body.get("data") if isinstance(body.get("data"), dict) else {}
        said = inner.get("message") or inner.get("msg") or inner.get("error") or inner.get("raw") or ""
        if isinstance(said, list):
            said = "; ".join(str(s) for s in said[:6])
        return str(said).strip()[:500]

    def validate_data(self, capability: str, payload: dict) -> dict:
        if capability == "postiz.channels":
            return {"platform": text(payload, "platform", 40).lower()}
        if capability == "postiz.posts":
            now = datetime.now(timezone.utc)
            start = moment(payload.get("start"), "start") or now - timedelta(days=7)
            end = moment(payload.get("end"), "end") or max(now, start) + timedelta(days=30)
            if end <= start:
                raise err("invalid_request", "end must be after start.")
            if end - start > timedelta(days=MAX_WINDOW_DAYS):
                raise err("invalid_request", f"start and end are more than {MAX_WINDOW_DAYS} days apart; read a shorter window.")
            state = text(payload, "state", 20).lower()
            if state and state not in STATES:
                raise err("invalid_request", f"state must be one of: {', '.join(STATES)}.")
            return {"start": stamp(start), "end": stamp(end), "state": state, "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS)}
        if capability == "postiz.analytics":
            channel, post = text(payload, "channel_id", 80), text(payload, "post_id", 80)
            if bool(channel) == bool(post):
                raise err("invalid_request", "pass channel_id (from postiz.channels) or post_id (from postiz.posts), one of the two.")
            return {"channel_id": path_id(channel, "channel_id") if channel else "",
                    "post_id": path_id(post, "post_id") if post else "", "days": limit(payload, 30, 365, field="days")}
        return self._validate_post(payload)

    def _validate_post(self, payload: dict) -> dict:
        channels = payload.get("channels")
        if isinstance(channels, str):
            channels = [channels]
        if not isinstance(channels, list) or not channels:
            raise err("invalid_request", "channels is required: the channels to post on, each a channel_id, handle or "
                                         "name from postiz.channels.")
        if len(channels) > MAX_CHANNELS:
            raise err("invalid_request", f"channels holds {len(channels)} entries; one post goes to {MAX_CHANNELS} at most.")
        wanted = []
        for c in channels:
            name = c.strip() if isinstance(c, str) else ""
            if not name or len(name) > 120:
                raise err("invalid_request", "each entry of channels is a channel_id, handle or name from postiz.channels.")
            if name.lower() not in [w.lower() for w in wanted]:
                wanted.append(name)
        thread = payload.get("thread")
        one = text(payload, "text", MAX_TEXT)
        if thread is not None and one:
            raise err("invalid_request", "pass text for one post or thread for several, not both.")
        if thread is None:
            thread = [one] if one else []
        if not isinstance(thread, list) or not thread:
            raise err("invalid_request", "text is required: what the post says (or thread, a list of texts posted as replies "
                                         "to one another).")
        if len(thread) > MAX_THREAD:
            raise err("invalid_request", f"thread holds {len(thread)} entries; the most is {MAX_THREAD}.")
        entries = []
        for entry in thread:
            if not isinstance(entry, str) or not entry.strip():
                raise err("invalid_request", "each entry of thread is a non-empty string.")
            if len(entry) > MAX_TEXT:
                raise err("invalid_request", f"one entry holds {len(entry)} characters; the most is {MAX_TEXT}.")
            entries.append(entry.strip())
        mode = text(payload, "mode", 20).lower() or "draft"
        if mode not in MODES:
            raise err("invalid_request", f"mode must be one of: {', '.join(MODES)}.")
        at = moment(payload.get("date"), "date", zone_required=True)
        now = datetime.now(timezone.utc)
        if mode == "schedule":
            if at is None:
                raise err("invalid_request", "date is required with mode \"schedule\": when the post goes out, e.g. "
                                             "2026-12-15T09:00:00Z.")
            if at < now - timedelta(minutes=5):
                raise err("invalid_request", "date is in the past; pass a future date, or mode \"now\" to publish at once.")
        if mode == "now":
            at = now
        media = payload.get("media_urls") or []
        if isinstance(media, str):
            media = [media]
        if not isinstance(media, list) or len(media) > MAX_MEDIA:
            raise err("invalid_request", f"media_urls is a list of up to {MAX_MEDIA} https links to an image or an mp4.")
        for url in media:
            if not isinstance(url, str) or not re.match(r"^https://[^\s/]+\.[^\s/]+/\S*$", url.strip()) or len(url) > 2000:
                raise err("invalid_request", "media_urls must be public https links to an image or an mp4.")
        settings = {} if payload.get("settings") is None else payload["settings"]
        if not isinstance(settings, dict):
            raise err("invalid_request", "settings is an object keyed by platform (x, reddit, youtube) or channel_id, each "
                                         "holding that network's own Postiz settings.")
        clean = {}
        for key, value in settings.items():
            if not isinstance(key, str) or not isinstance(value, dict):
                raise err("invalid_request", "settings is keyed by platform or channel_id; each value is an object.")
            if len(json.dumps(value)) > MAX_SETTINGS:
                raise err("invalid_request", f"the settings for {key[:40]} are too long.")
            clean[key.strip().lower()] = {k: v for k, v in value.items() if k != "__type"}
        short = payload.get("short_links", False)
        if not isinstance(short, bool):
            raise err("invalid_request", "short_links must be true or false.")
        return {"channels": wanted, "thread": entries, "mode": mode, "date": stamp(at or now),
                "media_urls": [u.strip() for u in media], "settings": clean, "short_links": short}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        return getattr(self, "_" + capability.split(".", 1)[1])(row, payload)

    @staticmethod
    def _channel(c: dict) -> dict:
        customer = c.get("customer") if isinstance(c.get("customer"), dict) else {}
        return {"channel_id": cut(c.get("id"), 80), "platform": cut(c.get("identifier"), 40).lower(),
                "name": cut(c.get("name"), 120), "handle": cut(c.get("profile"), 120), "picture": cut(c.get("picture"), 500),
                "disabled": bool(c.get("disabled")), "customer": cut(customer.get("name"), 120)}

    def _all_channels(self, row: dict) -> tuple[int, dict, list[dict]]:
        code, body = self.call(row, "GET", "/integrations")
        if code != 200:
            return code, body, []
        return 200, body, [c for c in map(self._channel, listed(body)) if c["channel_id"]]

    def _channels(self, row: dict, p: dict) -> tuple[int, dict]:
        code, body, rows = self._all_channels(row)
        if code != 200:
            return code, body
        if p["platform"]:
            rows = [c for c in rows if c["platform"] == p["platform"]]
        return 200, {"_name": row["name"], "_layer": "provider", "_rows": rows}

    def _posts(self, row: dict, p: dict) -> tuple[int, dict]:
        code, body = self.call(row, "GET", "/posts", query={"startDate": p["start"], "endDate": p["end"]})
        if code != 200:
            return code, body
        rows = []
        for post in listed(body, "posts"):
            on = post.get("integration") if isinstance(post.get("integration"), dict) else {}
            rows.append({"post_id": cut(post.get("id"), 80), "text": cut(post.get("content"), 5000),
                         "state": cut(post.get("state"), 20).lower(), "publish_date": cut(post.get("publishDate"), 40),
                         "url": cut(post.get("releaseURL"), 500), "error": cut(post.get("error"), 500),
                         "channel_id": cut(on.get("id"), 80), "platform": cut(on.get("providerIdentifier"), 40).lower(),
                         "channel": cut(on.get("name"), 120)})
        if p["state"]:
            rows = [r for r in rows if r["state"] == p["state"]]
        rows.sort(key=lambda r: r["publish_date"])
        return 200, {"_name": row["name"], "_layer": "provider", "_rows": rows[:p["limit"]], "_total": len(rows),
                     "_start": p["start"], "_end": p["end"]}

    def _pick(self, row: dict, rows: list[dict], wanted: str) -> tuple[dict | None, tuple[int, dict] | None]:
        low = wanted.lower().lstrip("@")
        found = [c for c in rows if c["channel_id"].lower() == wanted.lower()]
        if not found:
            found = [c for c in rows if low in (c["handle"].lower().lstrip("@"), c["name"].lower())]
        if not found:
            found = [c for c in rows if c["platform"] == low]
        have = ", ".join(f"{c['name'] or c['handle']} ({c['platform']}, {c['channel_id']})" for c in rows[:30]) or "none"
        if not found:
            return None, self.guard(row, f"This Postiz account has no channel \"{wanted}\". It has: {have}.", code=404)
        if len(found) > 1:
            return None, self.guard(row, f"\"{wanted}\" matches {len(found)} channels of this Postiz account: pass the "
                                         f"channel_id. It has: {have}.")
        if found[0]["disabled"]:
            return None, self.guard(row, f"The channel \"{found[0]['name'] or wanted}\" is disabled in Postiz: reconnect it "
                                         "there first (its access to the network lapsed).")
        return found[0], None

    def _post(self, row: dict, p: dict) -> tuple[int, dict]:
        code, body, rows = self._all_channels(row)
        if code != 200:
            return code, body
        targets = []
        for wanted in p["channels"]:
            channel, refusal = self._pick(row, rows, wanted)
            if refusal:
                return refusal
            if channel["channel_id"] not in [t["channel_id"] for t in targets]:
                targets.append(channel)
        settings = {}
        for c in targets:
            own = {**DEFAULT_SETTINGS.get(c["platform"], {}), **p["settings"].get(c["platform"], {}),
                   **p["settings"].get(c["channel_id"].lower(), {})}
            needs = NEEDS_SETTINGS.get(c["platform"])
            if needs and p["mode"] != "draft" and not (p["settings"].get(c["platform"]) or p["settings"].get(c["channel_id"].lower())):
                return self.guard(row, f"A {c['platform']} post needs its own settings: pass settings.{c['platform']} with "
                                       f"{needs}. Nothing was posted.", code=400)
            settings[c["channel_id"]] = {"__type": c["platform"], **own}
        images = []
        for url in p["media_urls"]:
            code, body = self.call(row, "POST", "/upload-from-url", body={"url": url})
            if code != 200:
                return code, {**body, "_media": url}
            inner = body.get("data") if isinstance(body.get("data"), dict) else {}
            if not inner.get("id") or not inner.get("path"):
                return self.guard(row, f"Postiz did not keep the file at {url[:200]}; nothing was posted.", code=502)
            images.append({"id": str(inner["id"]), "path": str(inner["path"])})
        value = [{"content": entry, "image": images if i == 0 else []} for i, entry in enumerate(p["thread"])]
        ask = {"type": p["mode"], "date": p["date"], "shortLink": p["short_links"], "tags": [],
               "posts": [{"integration": {"id": c["channel_id"]}, "value": value, "settings": settings[c["channel_id"]]}
                         for c in targets]}
        code, body = self.call(row, "POST", "/posts", body=ask)
        if code != 200:
            return code, body
        by_id = {c["channel_id"]: c for c in targets}
        made = [{"post_id": cut(m.get("postId"), 80), "channel_id": cut(m.get("integration"), 80),
                 "platform": by_id.get(str(m.get("integration")), {}).get("platform", ""),
                 "channel": by_id.get(str(m.get("integration")), {}).get("name", "")}
                for m in listed(body) if m.get("postId")]
        return 200, {"_name": row["name"], "_layer": "provider", "_made": made, "_mode": p["mode"], "_date": p["date"],
                     "_targets": len(targets), "_media": len(images)}

    def _analytics(self, row: dict, p: dict) -> tuple[int, dict]:
        path = f"/analytics/post/{p['post_id']}" if p["post_id"] else f"/analytics/{p['channel_id']}"
        code, body = self.call(row, "GET", path, query={"date": p["days"]})
        if code != 200:
            return code, body
        metrics = [{"metric": cut(m.get("label"), 80), "percentage_change": number(m.get("percentageChange")),
                    "points": [{"date": cut(d.get("date"), 40), "total": cut(d.get("total"), 40)}
                               for d in items(m.get("data"))][:400]}
                   for m in listed(body)]
        return 200, {"_name": row["name"], "_layer": "provider", "_metrics": metrics, "_days": p["days"],
                     "_of": {"post_id": p["post_id"]} if p["post_id"] else {"channel_id": p["channel_id"]}}

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        body, code = response.payload, response.status_code
        if capability == "postiz.post" and (code == 408 or body.get("_layer") == "network"):
            return Outcome("provider_timeout" if code == 408 else "provider_error", billable=False,
                           detail="Postiz did not answer in time, so the post may or may not have been saved. Read "
                                  "postiz.posts for that date before sending it again, or it could go out twice.")
        return super().classify(capability, response)

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == "postiz.channels" and not body.get("_rows"):
            return Outcome("no_match", billable=False,
                           detail="no channel is connected in this Postiz account: add one in Postiz first")
        if capability == "postiz.posts" and not body.get("_rows"):
            return Outcome("no_match", billable=False, detail="no post in that window")
        if capability == "postiz.analytics" and not body.get("_metrics"):
            return Outcome("no_match", billable=False, detail="Postiz holds no numbers for it yet")
        if capability == "postiz.post" and not body.get("_made"):
            return Outcome("provider_error", billable=False,
                           detail="Postiz accepted the request and named no post: read postiz.posts before sending it again.")
        return Outcome("succeeded", billable=True)

    def refused(self, code: int, body: dict) -> Outcome:
        if body.get("_media"):
            return Outcome("provider_error", billable=False,
                           detail=f"Postiz could not fetch {str(body['_media'])[:200]} (HTTP {code}: "
                                  f"{self.detail(body) or 'no detail'}): it takes a public https link to a jpeg, png, gif, "
                                  "webp or mp4. Nothing was posted.")
        if code == 413:
            return Outcome("provider_error", billable=False, detail="Postiz refused the post: it is too large.")
        return super().refused(code, body)

    def normalize_data(self, capability: str, b: dict) -> dict:
        head = {"account": b.get("_name") or ""}
        rows = b.get("_rows") or []
        if capability == "postiz.channels":
            return {**head, "channels": rows, "count": len(rows)}
        if capability == "postiz.posts":
            return {**head, "posts": rows, "count": len(rows), "total": b.get("_total"), "start": b.get("_start"),
                    "end": b.get("_end")}
        if capability == "postiz.analytics":
            return {**head, **(b.get("_of") or {}), "days": b.get("_days"), "metrics": b.get("_metrics") or []}
        made, mode = b.get("_made") or [], b.get("_mode")
        note = {"draft": "Saved as a draft in Postiz: nothing was published. Open it in the Postiz calendar to review and "
                         "schedule it.",
                "schedule": f"Scheduled in Postiz for {b.get('_date')}. Read postiz.posts after that date for the link, or "
                            "the error if a network refused it.",
                "now": "Sent to Postiz to publish now. Read postiz.posts in a minute for the link, or the error if a "
                       "network refused it."}[mode]
        if len(made) < (b.get("_targets") or 0):
            note += f" Postiz named {len(made)} of the {b.get('_targets')} channels asked for: check the others in Postiz."
        return {**head, "mode": mode, "date": b.get("_date"), "posts": made, "count": len(made),
                "media": b.get("_media") or 0, "published": mode == "now", "note": note}
