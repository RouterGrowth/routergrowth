"""Live ScrapeCreators adapter (2026-09-01): the failover behind Apify for
social data and ad libraries, one REST call per request."""

from .social_media import avatar_url

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .apify import _iso
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.scrapecreators.com"
TIMEOUT_S = 60
CREDIT_USD = 0.0
DEFAULT_LIMIT = 5

def _h(p): return {"handle": str(p["handle"]).lstrip("@")}
def _q(p): return {"query": str(p["query"])}
def _sub(p): return {"subreddit": str(p["handle"]).removeprefix("r/")}
def _li(p): return {"url": p["handle"] if str(p["handle"]).startswith("http") else f"https://www.linkedin.com/in/{p['handle']}/"}


ROUTES: dict[str, dict[str, tuple[str, object]]] = {
    "social.profile": {
        "x": ("/v1/twitter/profile", _h), "twitter": ("/v1/twitter/profile", _h),
        "instagram": ("/v1/instagram/profile", _h), "tiktok": ("/v1/tiktok/profile", _h),
        "youtube": ("/v1/youtube/channel", _h), "linkedin": ("/v1/linkedin/profile", _li),
    },
    "social.posts": {
        "x": ("/v1/twitter/user-tweets", _h), "twitter": ("/v1/twitter/user-tweets", _h),
        "instagram": ("/v2/instagram/user/posts", _h), "tiktok": ("/v3/tiktok/profile/videos", _h),
        "youtube": ("/v1/youtube/channel-videos", _h), "reddit": ("/v1/reddit/subreddit", _sub),
    },
    "social.search": {
        "x": ("/v1/twitter/search", _q), "twitter": ("/v1/twitter/search", _q),
        "tiktok": ("/v1/tiktok/search/keyword", _q), "youtube": ("/v1/youtube/search", _q),
        "reddit": ("/v1/reddit/search", _q),
    },
    "ads.search": {
        "*": ("/v1/facebook/adLibrary/search/ads", _q), "meta": ("/v1/facebook/adLibrary/search/ads", _q),
        "facebook": ("/v1/facebook/adLibrary/search/ads", _q),
    },
}
ENDPOINTS: dict[str, list[str]] = {cap: sorted({path for path, _ in table.values()}) for cap, table in ROUTES.items()}
ALIASES = {"twitter", "facebook"}
PLATFORMS: dict[str, list[str]] = {cap: [k for k in table if k not in ALIASES and k != "*"] for cap, table in ROUTES.items()}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CREDIT_USD), "per_result": 0}
                                      for cap in ("social.profile", "social.posts", "social.search", "ads.search")}


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _platform(capability: str, payload: dict) -> str | None:
    table = ROUTES.get(capability, {})
    key = str(payload.get("platform") or "").lower()
    if key:
        return key if key in table else None
    return "*" if "*" in table else None


def _items(body: dict) -> list[dict]:
    for key in ("data", "items", "posts", "videos", "tweets", "results", "ads", "searchResults", "medias"):
        v = body.get(key)
        if isinstance(v, list):
            return [i for i in v if isinstance(i, dict)]
        if isinstance(v, dict):
            for sub in ("items", "posts", "videos", "results"):
                if isinstance(v.get(sub), list):
                    return [i for i in v[sub] if isinstance(i, dict)]
    return []


class ScrapeCreatorsAdapter:
    provider_slug = "scrapecreators"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ROUTES)

    def validate_input(self, capability: str, payload: dict) -> dict:
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability not in ROUTES or _platform(capability, payload) is None:
            wired = ", ".join(PLATFORMS.get(capability, []))
            raise err("provider_not_available",
                      f"scrapecreators is not wired for platform '{payload.get('platform')}' on {capability}"
                      f" (available: {wired or 'none'}).")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        path, build = ROUTES[capability][_platform(capability, payload)]
        params = build(payload)
        started = time.monotonic()
        try:
            r = httpx.get(f"{API_BASE}{path}", params=params,
                          headers={"x-api-key": get_settings().scrapecreators_api_key}, timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "scrapecreators timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = str(body.get("error") or body.get("message") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="scrapecreators timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="scrapecreators rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="scrapecreators rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="scrapecreators platform account is out of credits")
        if code == 404:
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "not found")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"scrapecreators HTTP {code}: {detail}")
        if body.get("success") is False:
            return Outcome("provider_error", billable=False, detail=f"scrapecreators: {detail or 'request failed'}")
        if capability == "social.profile":
            ok = bool(_first(body, "username", "screen_name", "name", "user", "data", "channel", "id"))
        else:
            ok = bool(_items(body))
        if ok:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no items")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        return (0 if response.status_code >= 400 else round(CREDIT_USD * 1_000_000)), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        body = response.payload
        if capability == "social.profile":
            src = body.get("user") if isinstance(body.get("user"), dict) else (
                body.get("data") if isinstance(body.get("data"), dict) else body)
            return {"profile": {
                "avatar_url": avatar_url(src),
                "name": _first(src, "name", "full_name", "fullName", "nickname", "title") or "",
                "handle": _first(src, "username", "screen_name", "handle", "uniqueId", "unique_id", "publicIdentifier") or "",
                "followers": _first(src, "followers_count", "followersCount", "followerCount", "follower_count",
                                    "subscriberCount", "fans"),
                "bio": _first(src, "biography", "description", "bio", "signature", "headline") or "",
                "verified": _first(src, "verified", "is_verified", "isVerified"),
            }}
        items = _items(body)
        if capability in ("social.posts", "social.search"):
            posts = []
            for it in items:
                author = it.get("author") if isinstance(it.get("author"), dict) else (
                    it.get("user") if isinstance(it.get("user"), dict) else {})
                posts.append({
                    "author_avatar_url": avatar_url(author) or avatar_url(it),
                    "is_video": bool(it.get("video") or it.get("videoUrl") or it.get("is_video") or it.get("isVideo")),
                    "id": str(_first(it, "id", "id_str", "shortcode", "code", "videoId") or ""),
                    "url": _first(it, "url", "permalink", "webVideoUrl", "link") or "",
                    "text": str(_first(it, "text", "full_text", "caption", "desc", "title", "selftext") or "")[:2000],
                    "created_at": _first(it, "created_at", "createTime", "timestamp", "publishedAt", "taken_at") or "",
                    "author": _first(author, "username", "screen_name", "uniqueId", "name") or _first(it, "author", "ownerUsername") or "",
                    "engagement": {
                        "likes": _first(it, "like_count", "favorite_count", "diggCount", "likes", "likeCount", "score", "ups"),
                        "replies": _first(it, "comment_count", "reply_count", "commentCount", "comments", "num_comments"),
                        "reposts": _first(it, "retweet_count", "shareCount", "reposts"),
                        "views": _first(it, "view_count", "playCount", "views", "viewCount"),
                    },
                })
            return {"posts": posts, "provider_items": len(posts)}
        ads = []
        for it in items:
            snapshot = it.get("snapshot") if isinstance(it.get("snapshot"), dict) else it
            ads.append({
                "advertiser": _first(it, "page_name", "pageName", "advertiser") or "",
                "headline": _first(snapshot, "title", "link_title", "headline") or "",
                "text": str(_first(snapshot, "body", "text", "ad_creative_body") or "")[:2000],
                "url": _first(it, "ad_snapshot_url", "url", "link") or "",
                "started_at": _iso(_first(it, "start_date", "startDate", "ad_delivery_start_time")),
            })
        return {"ads": ads, "provider_items": len(ads)}
