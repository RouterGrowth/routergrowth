"""Live TikHub adapter (2026-09-01): breadth provider for social data, the
only route to Douyin, Threads, Weibo and Xiaohongshu, and to TikTok's ad
library."""

from .social_media import avatar_url

import re
import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .apify import _iso
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.tikhub.io"
TIMEOUT_S = 60
CREDIT_USD = 0.0
DEFAULT_LIMIT = 10


def _n(p: dict) -> int:
    return max(1, min(int(p.get("limit") or DEFAULT_LIMIT), 50))


def _handle(p: dict) -> str:
    return str(p["handle"]).strip().lstrip("@").removeprefix("r/")


def _steps(capability: str, platform: str) -> list[tuple]:
    return ROUTES[capability][platform]


def _tiktok_video_id(url: str) -> str | None:
    m = re.search(r"/video/(\d+)", url)
    return m.group(1) if m else None


def _instagram_shortcode(url: str) -> str | None:
    m = re.search(r"/(?:p|reel|reels)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def _youtube_video_id(url: str) -> str | None:
    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{6,})", url)
    return m.group(1) if m else None


def _reddit_post_id(url: str) -> str | None:
    m = re.search(r"/comments/([a-z0-9]+)", url)
    return m.group(1) if m else None


ROUTES: dict[str, dict[str, list[tuple]]] = {
    "social.profile": {
        "tiktok": [("GET", "/api/v1/tiktok/app/v3/handler_user_profile", lambda p, _: {"unique_id": _handle(p)})],
        "douyin": [("GET", "/api/v1/douyin/web/handler_user_profile_v2", lambda p, _: {"unique_id": _handle(p)})],
        "instagram": [("GET", "/api/v1/instagram/v1/fetch_user_info_by_username", lambda p, _: {"username": _handle(p)})],
        "x": [("GET", "/api/v1/twitter/web/fetch_user_profile", lambda p, _: {"screen_name": _handle(p)})],
        "youtube": [("GET", "/api/v1/youtube/web/get_channel_id", lambda p, _: {"channel_name": _handle(p)}),
                    ("GET", "/api/v1/youtube/web/get_channel_info", lambda p, cid: {"channel_id": cid})],
        "threads": [("GET", "/api/v1/threads/web/fetch_user_info", lambda p, _: {"username": _handle(p)})],
        "weibo": [("GET", "/api/v1/weibo/web/fetch_user_info", lambda p, _: {"uid": _handle(p)})],
        "xiaohongshu": [("GET", "/api/v1/xiaohongshu/web_v3/fetch_user_info", lambda p, _: {"user_id": _handle(p)})],
    },
    "social.posts": {
        "tiktok": [("GET", "/api/v1/tiktok/app/v3/fetch_user_post_videos", lambda p, _: {"unique_id": _handle(p), "count": _n(p)})],
        "douyin": [("GET", "/api/v1/douyin/web/handler_user_profile_v2", lambda p, _: {"unique_id": _handle(p)}),
                   ("GET", "/api/v1/douyin/web/fetch_user_post_videos", lambda p, sid: {"sec_user_id": sid, "count": _n(p)})],
        "instagram": [("GET", "/api/v1/instagram/v1/fetch_user_info_by_username", lambda p, _: {"username": _handle(p)}),
                      ("GET", "/api/v1/instagram/v1/fetch_user_posts_v2", lambda p, uid: {"user_id": uid, "count": _n(p)})],
        "x": [("GET", "/api/v1/twitter/web/fetch_user_post_tweet", lambda p, _: {"screen_name": _handle(p)})],
        "youtube": [("GET", "/api/v1/youtube/web/get_channel_id", lambda p, _: {"channel_name": _handle(p)}),
                    ("GET", "/api/v1/youtube/web/get_channel_videos_v2", lambda p, cid: {"channel_id": cid})],
        "threads": [("GET", "/api/v1/threads/web/fetch_user_info", lambda p, _: {"username": _handle(p)}),
                    ("GET", "/api/v1/threads/web/fetch_user_posts", lambda p, uid: {"user_id": uid})],
        "reddit": [("GET", "/api/v1/reddit/app/fetch_subreddit_feed", lambda p, _: {"subreddit_name": _handle(p), "sort": "new"})],
        "weibo": [("GET", "/api/v1/weibo/web_v2/fetch_user_posts", lambda p, _: {"uid": _handle(p)})],
        "xiaohongshu": [("GET", "/api/v1/xiaohongshu/app_v2/get_user_posted_notes", lambda p, _: {"user_id": _handle(p)})],
    },
    "social.search": {
        "tiktok": [("GET", "/api/v1/tiktok/app/v3/fetch_video_search_result", lambda p, _: {"keyword": p["query"], "count": _n(p)})],
        "douyin": [("POST", "/api/v1/douyin/search/fetch_general_search_v3", lambda p, _: {"keyword": p["query"], "count": _n(p)})],
        "instagram": [("GET", "/api/v1/instagram/v1/fetch_hashtag_posts", lambda p, _: {"hashtag": str(p["query"]).lstrip("#").replace(" ", "")})],
        "x": [("GET", "/api/v1/twitter/web/fetch_search_timeline", lambda p, _: {"keyword": p["query"], "search_type": "Latest"})],
        "youtube": [("GET", "/api/v1/youtube/web/search_video", lambda p, _: {"search_query": p["query"]})],
        "threads": [("GET", "/api/v1/threads/web/search_recent", lambda p, _: {"query": p["query"]})],
        "reddit": [("GET", "/api/v1/reddit/app/fetch_dynamic_search", lambda p, _: {"query": p["query"], "search_type": "posts", "sort": "new"})],
        "weibo": [("GET", "/api/v1/weibo/web/fetch_search", lambda p, _: {"keyword": p["query"]})],
        "xiaohongshu": [("GET", "/api/v1/xiaohongshu/app_v2/search_notes", lambda p, _: {"keyword": p["query"], "page": 1})],
    },
    "social.comments": {
        "tiktok": [("GET", "/api/v1/tiktok/app/v3/fetch_video_comments", lambda p, _: {"aweme_id": _tiktok_video_id(p["url"]), "count": _n(p)})],
        "instagram": [("GET", "/api/v1/instagram/v1/shortcode_to_media_id", lambda p, _: {"shortcode": _instagram_shortcode(p["url"])}),
                      ("GET", "/api/v1/instagram/v1/fetch_post_comments_v2", lambda p, mid: {"media_id": mid})],
        "youtube": [("GET", "/api/v1/youtube/web_v2/get_video_comments", lambda p, _: {"video_id": _youtube_video_id(p["url"]), "sort_by": "top"})],
        "reddit": [("GET", "/api/v1/reddit/app/fetch_post_comments", lambda p, _: {"post_id": _reddit_post_id(p["url"]), "sort_type": "top"})],
        "threads": [("GET", "/api/v1/threads/web/fetch_post_detail_v2", lambda p, _: {"url": p["url"]}),
                    ("GET", "/api/v1/threads/web/fetch_post_comments", lambda p, pid: {"post_id": pid})],
    },
    "ads.search": {
        "tiktok": [("POST", "/api/v1/tiktok/ads/search_ads", lambda p, _: {"keyword": p["query"], "page": 1, "limit": _n(p)})],
    },
}
COMMENT_HOSTS = {"tiktok.com": "tiktok", "instagram.com": "instagram", "youtube.com": "youtube", "youtu.be": "youtube",
                 "reddit.com": "reddit", "threads.net": "threads", "threads.com": "threads"}
ENDPOINTS: dict[str, list[str]] = {cap: sorted({path for steps in table.values() for _, path, _b in steps})
                                   for cap, table in ROUTES.items()}
PLATFORMS: dict[str, list[str]] = {cap: list(table) for cap, table in ROUTES.items()}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {
    cap: {"base": price(CREDIT_USD * max(len(steps) for steps in table.values())), "per_result": 0}
    for cap, table in ROUTES.items()}

_ID_KEYS = ("sec_user_id", "secUid", "sec_uid", "user_id", "id", "pk", "channel_id", "channelId", "media_id", "post_id", "code")
_LIST_KEYS = ("aweme_list", "itemList", "item_list", "items", "list", "posts", "videos", "notes", "tweets", "timeline",
              "children", "edges", "comments", "comment_list", "results", "materials", "ads", "data", "feed", "cards")
_TEXT_KEYS = ("desc", "text", "full_text", "caption", "title", "content", "note_title", "display_title", "selftext",
              "text_raw", "ad_title")


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _find_id(obj, depth: int = 0):
    """First plausible id in a platform payload (breadth-first, shallow)."""
    if depth > 4 or not isinstance(obj, (dict, list)):
        return None
    if isinstance(obj, dict):
        for k in _ID_KEYS:
            v = obj.get(k)
            if isinstance(v, (str, int)) and str(v):
                return str(v)
        for v in obj.values():
            found = _find_id(v, depth + 1)
            if found:
                return found
    else:
        for v in obj[:3]:
            found = _find_id(v, depth + 1)
            if found:
                return found
    return None


_PROFILE_KEYS = ("unique_id", "uniqueId", "username", "screen_name", "nickname", "name", "full_name", "title",
                 "channelName", "red_id", "id", "pk", "user_id")


def _profile_src(data) -> dict:
    """The user object inside a profile payload, one level of wrapping tolerated."""
    src = data if isinstance(data, dict) else {}
    for k in ("user", "userInfo", "user_info", "author", "channel", "data", "result"):
        if isinstance(src.get(k), dict) and any(x in src[k] for x in _PROFILE_KEYS):
            return src[k]
    return src


def _rows(obj, depth: int = 0) -> list[dict]:
    """The largest list of post-like dicts anywhere in the payload."""
    if depth > 5:
        return []
    best: list[dict] = []
    if isinstance(obj, list):
        dicts = [x for x in obj if isinstance(x, dict)]
        if dicts and any(any(k in x for k in _TEXT_KEYS) for x in dicts[:5]):
            best = dicts
        for x in obj[:20]:
            cand = _rows(x, depth + 1)
            if len(cand) > len(best):
                best = cand
    elif isinstance(obj, dict):
        for k in _LIST_KEYS:
            if k in obj:
                cand = _rows(obj[k], depth + 1)
                if len(cand) > len(best):
                    best = cand
        for k, v in obj.items():
            if k in _LIST_KEYS:
                continue
            if isinstance(v, (dict, list)):
                cand = _rows(v, depth + 1)
                if len(cand) > len(best):
                    best = cand
    return best


class TikHubAdapter:
    provider_slug = "tikhub"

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
        if capability not in ROUTES:
            raise err("provider_not_available", f"tikhub does not serve {capability}.")
        if capability == "social.comments" and not payload.get("platform"):
            host = str(payload.get("url", "")).lower().split("//")[-1].split("/")[0].removeprefix("www.").removeprefix("m.")
            platform = next((v for k, v in COMMENT_HOSTS.items() if host == k or host.endswith("." + k)), None)
            if platform:
                payload = {**payload, "platform": platform}
        platform = str(payload.get("platform") or ("tiktok" if capability == "ads.search" else "")).lower()
        if platform not in ROUTES[capability]:
            raise err("provider_not_available",
                      f"tikhub is not wired for platform '{payload.get('platform')}' on {capability} "
                      f"(available: {', '.join(PLATFORMS[capability])}).")
        payload = {**payload, "platform": platform}
        if capability == "social.comments":
            probe = _steps(capability, platform)[0][2](payload, None)
            if any(v is None for v in probe.values()):
                raise err("invalid_request", f"Could not read a post id from url for {platform}.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        steps = ROUTES.get(capability, {}).get(str(payload.get("platform") or "").lower())
        if steps:
            return Quote(price_micro=price(CREDIT_USD * len(steps)))
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        headers = {"Authorization": f"Bearer {get_settings().tikhub_api_key}", "Accept": "application/json"}
        started = time.monotonic()
        calls: list[dict] = []
        carry = None
        try:
            for method, path, build in _steps(capability, payload["platform"]):
                args = build(payload, carry)
                if method == "POST":
                    r = httpx.post(f"{API_BASE}{path}", json=args, headers=headers, timeout=TIMEOUT_S)
                else:
                    r = httpx.get(f"{API_BASE}{path}", params=args, headers=headers, timeout=TIMEOUT_S)
                body = parse_json(r)
                calls.append({"path": path, "http_status": r.status_code, "body": body})
                code = r.status_code if r.status_code >= 400 else int(body.get("code") or 200)
                if code >= 400:
                    return RawProviderResponse(code, {"calls": calls}, int((time.monotonic() - started) * 1000))
                carry = _find_id(body.get("data"))
                if carry is None and len(_steps(capability, payload["platform"])) > 1:
                    break
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "tikhub timed out", "calls": calls},
                                       int((time.monotonic() - started) * 1000))
        return RawProviderResponse(200, {"calls": calls}, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        code = response.status_code
        calls = response.payload.get("calls", [])
        last = (calls[-1].get("body") or {}) if calls else {}
        detail = str(last.get("message") or last.get("detail") or response.payload.get("error") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="tikhub timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="tikhub rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="tikhub rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="tikhub platform account is out of credits")
        if code == 404:
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "not found")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"tikhub {code}: {detail}")
        data = last.get("data")
        if capability == "social.profile":
            ok = bool(_first(_profile_src(data), *_PROFILE_KEYS))
        else:
            ok = bool(_rows(data))
        if ok:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no items")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        n = len(response.payload.get("calls", [])) if isinstance(response.payload, dict) else 0
        return round(n * CREDIT_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        calls = response.payload.get("calls", [])
        data = (calls[-1].get("body") or {}).get("data") if calls else {}
        if capability == "social.profile":
            src = _profile_src(data)
            stats = src.get("stats") if isinstance(src.get("stats"), dict) else (
                data.get("stats") if isinstance(data, dict) and isinstance(data.get("stats"), dict) else src)
            return {"profile": {
                "avatar_url": avatar_url(src),
                "name": _first(src, "nickname", "name", "full_name", "screen_name", "title", "channelName") or "",
                "handle": _first(src, "unique_id", "uniqueId", "username", "screen_name", "handle", "red_id") or "",
                "followers": _first(stats, "follower_count", "followerCount", "followers_count", "followers", "fans",
                                    "subscriberCount", "subscriber_count"),
                "bio": _first(src, "signature", "biography", "description", "desc", "bio") or "",
                "verified": _first(src, "verified", "is_verified", "verification_type"),
            }}
        rows = _rows(data)
        if capability == "social.comments":
            comments = [{
                "id": str(_first(it, "cid", "id", "comment_id", "pk") or ""),
                "text": str(_first(it, "text", "content", "body", "comment") or "")[:2000],
                "author": _first(it.get("user") if isinstance(it.get("user"), dict) else it, "unique_id", "uniqueId",
                                 "username", "nickname", "author", "screen_name") or "",
                "likes": _first(it, "digg_count", "like_count", "likeCount", "likes", "score", "voteCount"),
                "replies": _first(it, "reply_comment_total", "reply_count", "child_comment_count", "replyCount"),
                "created_at": _first(it, "create_time", "created_at", "timestamp", "publishedTimeText") or "",
                "url": "",
            } for it in rows]
            return {"comments": comments, "provider_items": len(comments)}
        if capability == "ads.search":
            ads = [{
                "advertiser": _first(it, "brand_name", "advertiser", "page_name") or "",
                "headline": _first(it, "ad_title", "title") or "",
                "text": str(_first(it, "ad_text", "desc", "text") or "")[:2000],
                "url": _first(it, "video_url", "url", "landing_page") or "",
                "started_at": _iso(_first(it, "first_shown_date", "start_date", "create_time")),
            } for it in rows]
            return {"ads": ads, "provider_items": len(ads)}
        posts = []
        for it in rows:
            author = it.get("author") if isinstance(it.get("author"), dict) else (
                it.get("user") if isinstance(it.get("user"), dict) else {})
            stats = it.get("statistics") if isinstance(it.get("statistics"), dict) else (
                it.get("stats") if isinstance(it.get("stats"), dict) else it)
            posts.append({
                    "author_avatar_url": avatar_url(author) or avatar_url(it),
                    "is_video": bool(it.get("video") or it.get("videoUrl") or it.get("is_video") or it.get("isVideo")),
                "id": str(_first(it, "aweme_id", "id", "id_str", "note_id", "code", "pk", "videoId", "mid") or ""),
                "url": _first(it, "share_url", "url", "permalink", "webVideoUrl") or "",
                "text": str(_first(it, *_TEXT_KEYS) or "")[:2000],
                "created_at": _first(it, "create_time", "created_at", "taken_at", "publishedAt", "timestamp") or "",
                "author": _first(author, "unique_id", "uniqueId", "username", "nickname", "screen_name", "name")
                          or _first(it, "author_name", "channelName") or "",
                "engagement": {
                    "likes": _first(stats, "digg_count", "like_count", "likeCount", "favorite_count", "liked_count", "likes", "score", "ups"),
                    "replies": _first(stats, "comment_count", "commentCount", "reply_count", "comments_count", "num_comments"),
                    "reposts": _first(stats, "share_count", "shareCount", "retweet_count", "reposts_count"),
                    "views": _first(stats, "play_count", "playCount", "view_count", "viewCount", "views"),
                },
            })
        return {"posts": posts, "provider_items": len(posts)}
