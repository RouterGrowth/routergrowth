"""Priced by the catalog."""
from ..adapters.tikhub import VERIFIED, TikHubAdapter
from ._runner import main_for

PAYLOADS = {
    "social.profile": {"platform": "tiktok", "handle": "tiktok"},
    "social.profile:instagram": {"platform": "instagram", "handle": "instagram"},
    "social.profile:threads": {"platform": "threads", "handle": "zuck"},
    "social.posts": {"platform": "tiktok", "handle": "tiktok", "limit": 3},
    "social.posts:x": {"platform": "x", "handle": "AnthropicAI", "limit": 3},
    "social.posts:reddit": {"platform": "reddit", "handle": "r/startups", "limit": 3},
    "social.posts:youtube": {"platform": "youtube", "handle": "@mkbhd", "limit": 3},
    "social.search": {"platform": "tiktok", "query": "startup marketing", "limit": 3},
    "social.search:x": {"platform": "x", "query": "openrouter", "limit": 3},
    "social.search:threads": {"platform": "threads", "query": "openrouter", "limit": 3},
    "social.search:xiaohongshu": {"platform": "xiaohongshu", "query": "AI agents", "limit": 3},
    "social.comments": {"url": "https://www.tiktok.com/@tiktok/video/7106594312292453675", "limit": 3},
    "social.comments:youtube": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "limit": 3},
    "ads.search": {"query": "crm software", "platform": "tiktok", "limit": 3},
}
if __name__ == "__main__":
    raise SystemExit(main_for("tikhub", TikHubAdapter, PAYLOADS, lambda s: bool(s.tikhub_api_key), VERIFIED))
