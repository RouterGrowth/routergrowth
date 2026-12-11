
import importlib

import pytest

from app.adapters.base import RawProviderResponse
from app.catalog import provider_status


def _fresh():
    return importlib.import_module("app.adapters.tikhub")


def _resp(code, *bodies):
    return RawProviderResponse(code, {"calls": [{"path": "/x", "http_status": 200, "body": b} for b in bodies]}, 10)


def test_routes_and_status():
    t = _fresh()
    assert provider_status("tikhub") == "ready"
    assert t.PLATFORMS["social.posts"] == ["tiktok", "douyin", "instagram", "x", "youtube", "threads", "reddit", "weibo", "xiaohongshu"]
    assert t.PLATFORMS["ads.search"] == ["tiktok"]
    assert len(t._steps("social.posts", "instagram")) == 2 and len(t._steps("social.posts", "x")) == 1
    assert t._steps("social.search", "douyin")[0][0] == "POST"


def test_validate_infers_platform_and_extracts_ids():
    t = _fresh()
    a = t.TikHubAdapter(0)
    p = a.validate_input("social.comments", {"url": "https://www.tiktok.com/@u/video/7106594312292453675"})
    assert p["platform"] == "tiktok" and t._tiktok_video_id(p["url"]) == "7106594312292453675"
    assert t._instagram_shortcode("https://www.instagram.com/reel/CxHCzO2MjP-/") == "CxHCzO2MjP-"
    assert t._youtube_video_id("https://youtu.be/dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert t._reddit_post_id("https://www.reddit.com/r/startups/comments/1ncf59q/whats/") == "1ncf59q"
    assert a.validate_input("ads.search", {"query": "crm"})["platform"] == "tiktok"
    with pytest.raises(importlib.import_module("app.errors").ApiError):
        a.validate_input("social.posts", {"platform": "pinterest", "handle": "x"})
    with pytest.raises(importlib.import_module("app.errors").ApiError):
        a.validate_input("social.comments", {"url": "https://www.tiktok.com/@u"})
    step = t._steps("social.posts", "tiktok")[0]
    assert step[2]({"handle": "@tiktok", "limit": 3}, None) == {"unique_id": "tiktok", "count": 3}


def test_id_and_row_extraction_walk_platform_payloads():
    t = _fresh()
    assert t._find_id({"data": {"user": {"sec_uid": "MS4w", "nickname": "x"}}}) == "MS4w"
    assert t._find_id({"data": {"items": [{"id": "123"}]}}) == "123"
    tiktok = {"aweme_list": [{"aweme_id": "1", "desc": "hello", "create_time": 1, "share_url": "https://t/1",
                              "author": {"unique_id": "tiktok", "nickname": "TikTok"},
                              "statistics": {"digg_count": 5, "comment_count": 1, "share_count": 2, "play_count": 100}}]}
    rows = t._rows(tiktok)
    assert len(rows) == 1 and rows[0]["desc"] == "hello"
    nested = {"data": {"data": {"list": [{"note_id": "n1", "display_title": "note"}, {"note_id": "n2", "display_title": "two"}]}}}
    assert len(t._rows(nested)) == 2
    assert t._rows({"data": {"count": 0}}) == []


