
import json

import httpx
import pytest

from app.adapters import dataforseo as dfs
from app.adapters import get_adapter, live_capabilities, wired_capabilities
from app.adapters.base import RawProviderResponse
from app.adapters import wired_pricing
from app.adapters.dataforseo import (ASSISTANTS, BUILDERS, ENDPOINTS, PRICING, SERP_ENGINES,
                                     DataForSEOAdapter, _aeo_task, _backlinks_rows_task, _keywords_task,
                                     _serp_task, paths_for)
from app.adapters.mock import MockAdapter
from app.config import get_settings
from app.errors import ApiError


def _resp(status, *bodies):
    return RawProviderResponse(
        status_code=status,
        payload={"responses": [{"path": "/x", "http_status": status, "body": b} for b in bodies]},
        duration_ms=10)


def _ok(result: dict, data: dict | None = None) -> dict:
    return {"status_code": 20000, "status_message": "Ok.",
            "tasks": [{"status_code": 20000, "status_message": "Ok.", "cost": 0.002,
                       "data": data or {}, "result": [result]}]}


SERP_OK = _ok({"keyword": "best crm", "se_results_count": 123000, "items": [
    {"type": "ai_overview", "rank_absolute": 1,
     "references": [{"url": "https://a.com/guide"}, {"url": "https://b.com"}]},
    {"type": "organic", "rank_group": 1, "rank_absolute": 2, "domain": "a.com",
     "title": "Top CRMs", "url": "https://a.com", "description": "list"},
    {"type": "people_also_ask", "rank_absolute": 3},
    {"type": "organic", "rank_group": 2, "rank_absolute": 4, "domain": "b.com",
     "title": "CRM guide", "url": "https://b.com", "description": "guide"},
]})

KEYWORDS_OK = _ok({"seed_keyword": "crm software",
                   "seed_keyword_data": {"keyword_info": {"search_volume": 40500, "cpc": 12.4,
                                                          "competition": 0.71,
                                                          "competition_level": "HIGH"}},
                   "items": [
                       {"keyword": "crm software for small business",
                        "keyword_info": {"search_volume": 5400, "cpc": 15.1, "competition": 0.8,
                                         "competition_level": "HIGH"}},
                       {"keyword": "free crm software",
                        "keyword_info": {"search_volume": 9900, "cpc": 8.2, "competition": 0.5,
                                         "competition_level": "MEDIUM"}},
                   ]})

SUMMARY_OK = _ok({"target": "example.com", "rank": 512, "backlinks": 8123,
                  "referring_domains": 640, "referring_domains_nofollow": 90,
                  "referring_ips": 600, "first_seen": "2015-01-02 00:00:00 +00:00"})

ROWS_OK = _ok({"target": "example.com", "total_count": 8123, "items_count": 2, "items": [
    {"url_from": "https://blog.a.com/post", "domain_from": "blog.a.com",
     "url_to": "https://example.com/", "anchor": "Example", "dofollow": True,
     "rank": 300, "domain_from_rank": 450, "first_seen": "2024-05-01 00:00:00 +00:00"},
    {"url_from": "https://b.org/links", "domain_from": "b.org",
     "url_to": "https://example.com/pricing", "anchor": "pricing", "dofollow": False,
     "rank": 120, "domain_from_rank": 200, "first_seen": "2025-01-10 00:00:00 +00:00"},
]})

OVERVIEW_OK = _ok({"target": "example.com", "location_code": 2840, "language_code": "en", "items": [
    {"metrics": {"organic": {"pos_1": 5, "pos_2_3": 10, "pos_4_10": 40, "count": 900, "etv": 12345.6,
                             "estimated_paid_traffic_cost": 5000.0, "is_new": 3, "is_up": 7,
                             "is_down": 4, "is_lost": 1},
                 "paid": {"pos_1": 1, "count": 12, "etv": 300.0}}}]})

RANKED_OK = _ok({"target": "example.com", "total_count": 900, "items": [
    {"keyword_data": {"keyword": "example crm", "keyword_info": {"search_volume": 1000, "cpc": 2.5,
                                                                   "competition": 0.3}},
     "ranked_serp_element": {"serp_item": {"rank_absolute": 3, "rank_group": 2,
                                            "url": "https://example.com/crm", "title": "Example CRM",
                                            "etv": 120.5}}}]})

COMPETITORS_OK = _ok({"target": "example.com", "items": [
    {"domain": "example.com", "avg_position": 1.0, "intersections": 900,
     "full_domain_metrics": {"organic": {"count": 900, "etv": 1.0}}, "metrics": {"organic": {"count": 900}}},
    {"domain": "rival.com", "avg_position": 4.2, "intersections": 150,
     "full_domain_metrics": {"organic": {"count": 5000, "etv": 80000.0}},
     "metrics": {"organic": {"count": 150, "etv": 2000.0}}}]})

AUDIT_OK = _ok({"items": [
    {"url": "https://example.com/pricing", "status_code": 200, "onpage_score": 88.5,
     "page_timing": {"time_to_interactive": 900, "dom_complete": 1200, "download_time": 200},
     "meta": {"title": "Pricing", "description": "Plans", "canonical": "https://example.com/pricing",
              "htags": {"h1": ["Pricing"], "h2": ["Starter", "Pro"]},
              "internal_links_count": 12, "external_links_count": 3, "images_count": 4,
              "content": {"plain_text_word_count": 540}},
     "checks": {"is_https": True, "no_title": False, "low_content_rate": True,
                "no_h1_tag": False, "seo_friendly_url": True, "duplicate_meta_tags": True}}]})

TECH_OK = _ok({"domain": "example.com", "title": "Example", "description": "An example",
               "domain_rank": 512, "country_iso_code": "US", "language_code": "en",
               "emails": ["hi@example.com"], "phone_numbers": [], "social_graph_urls": ["https://x.com/example"],
               "last_visited": "2026-08-30 00:00:00 +00:00",
               "technologies": {"web_development": {"javascript_libraries": ["React"],
                                                    "programming_languages": ["Node.js"]},
                                "add_ons": {"analytics": ["Google Analytics", "Segment"]}}})

AEO_OK = _ok({"model_name": "gpt-4o-mini", "input_tokens": 20, "output_tokens": 150, "money_spent": 0.0003,
              "web_search": True, "items": [{"sections": [
                  {"text": "For a bootstrapped startup, HubSpot's free tier is a common pick.",
                   "annotations": [{"url": "https://www.hubspot.com/pricing", "title": "HubSpot"},
                                   {"url": "https://www.reddit.com/r/startups/x", "title": "Reddit"}]},
                  {"text": "Pipedrive is the usual alternative.",
                   "annotations": [{"url": "https://www.hubspot.com/pricing", "title": "HubSpot"}]}]}]},
             data={"user_prompt": "best crm for a bootstrapped startup?", "model_name": "gpt-4o-mini"})

PLACES_OK = _ok({"keyword": "coworking space", "items": [
    {"type": "maps_search", "rank_absolute": 1, "title": "Cowork Lyon", "category": "Coworking space",
     "address": "1 Rue Example, Lyon", "phone": "+33 4 00 00 00 00", "url": "https://cowork.example",
     "domain": "cowork.example", "rating": {"value": 4.7, "votes_count": 128}, "place_id": "ChIJabc",
     "latitude": 45.76, "longitude": 4.83, "is_claimed": True},
    {"type": "maps_paid_item", "title": "Ad"}]})

NEWS_OK = _ok({"keyword": "OpenAI", "items": [
    {"type": "top_stories", "items": [{"source": "Reuters", "domain": "reuters.com", "title": "OpenAI raises",
                                       "url": "https://reuters.com/a", "timestamp": "2026-09-01 08:00:00 +00:00"}]},
    {"type": "news_search", "title": "OpenAI ships", "url": "https://verge.com/b", "domain": "verge.com",
     "source": "The Verge", "snippet": "...", "timestamp": "2026-09-01 07:00:00 +00:00"}]})


def test_registry_defaults_to_mock():
    get_settings.cache_clear()
    assert isinstance(get_adapter("dataforseo", "seo.serp"), MockAdapter)


def test_registry_serves_live_dataforseo_when_credentialed(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("DATAFORSEO_LOGIN", "login@example.com")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "secret")
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    get_settings.cache_clear()
    try:
        assert live_capabilities("dataforseo") == set(ENDPOINTS)
        for cap in ENDPOINTS:
            assert type(get_adapter("dataforseo", cap)).__name__ == "DataForSEOAdapter", cap
        assert live_capabilities("apify") == set()
        assert type(get_adapter("leadmagic", "contact.find")).__name__ == "MockAdapter"
    finally:
        get_settings.cache_clear()


def test_registry_needs_both_login_and_password(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("DATAFORSEO_LOGIN", "login@example.com")
    monkeypatch.delenv("DATAFORSEO_PASSWORD", raising=False)
    get_settings.cache_clear()
    try:
        assert live_capabilities("dataforseo") == set()
        assert isinstance(get_adapter("dataforseo", "seo.serp"), MockAdapter)
    finally:
        get_settings.cache_clear()


def test_static_wiring_is_credential_independent():
    get_settings.cache_clear()
    assert wired_capabilities("dataforseo") == set(ENDPOINTS)
    assert "aeo.answer" in wired_capabilities("dataforseo")
    assert wired_capabilities("findymail") == {"contact.find", "contact.verify", "contact.phone"}
    assert wired_capabilities("peopledatalabs") == set()


def test_live_routing_prefers_dataforseo_on_serp_when_both_live(monkeypatch):
    import importlib
    rank = importlib.import_module("app.routing").rank
    fresh_settings = importlib.import_module("app.config").get_settings
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("APIFY_API_TOKEN", "apify_test_token")
    monkeypatch.setenv("DATAFORSEO_LOGIN", "login@example.com")
    monkeypatch.setenv("DATAFORSEO_PASSWORD", "secret")
    get_settings.cache_clear()
    fresh_settings.cache_clear()
    try:
        assert [c.provider for c in rank("seo.serp", "best_value", None)] == ["dataforseo", "apify"]
        assert [c.provider for c in rank("web.search", "best_value", None)] == ["dataforseo", "apify"]
        assert [c.provider for c in rank("seo.keywords", "best_value", None)] == ["dataforseo"]
        assert [c.provider for c in rank("company.technologies", "best_value", None)] == ["dataforseo"]
        assert [c.provider for c in rank("aeo.answer", "best_value", None)] == ["dataforseo"]
    finally:
        get_settings.cache_clear()
        fresh_settings.cache_clear()


def test_serp_task_defaults_and_locale():
    t = _serp_task({"keyword": "best crm"})
    assert t["keyword"] == "best crm" and t["location_name"] == "United States"
    assert t["language_code"] == "en" and t["depth"] == 10
    t = _serp_task({"keyword": "meilleur crm", "location": "France", "language": "fr"})
    assert t["location_name"] == "France" and t["language_code"] == "fr"
    t = _serp_task({"keyword": "x", "location": "2250", "language": "French"})
    assert t["location_code"] == 2250 and t["language_name"] == "French"
    assert _serp_task({"query": "via web.search"})["keyword"] == "via web.search"


def test_paths_follow_engine_and_assistant():
    assert paths_for("seo.serp", {"keyword": "x"}) == [SERP_ENGINES["google"]]
    assert paths_for("seo.serp", {"keyword": "x", "engine": "bing"}) == [SERP_ENGINES["bing"]]
    assert paths_for("aeo.answer", {"prompt": "x", "assistant": "perplexity"}) == [ASSISTANTS["perplexity"][0]]
    assert paths_for("seo.backlinks", {"domain": "x"}) == ENDPOINTS["seo.backlinks"]


def test_keywords_task_lowercases_and_limits():
    t = _keywords_task({"keyword": "CRM Software", "limit": 5})
    assert t["keyword"] == "crm software" and t["limit"] == 5
    assert t["include_seed_keyword"] is True


def test_backlinks_task_cleans_domain():
    t = _backlinks_rows_task({"domain": "https://www.Example.com/"})
    assert t["target"] == "example.com" and t["mode"] == "one_per_domain" and t["limit"] == 20


def test_every_capability_has_builders_and_pricing():
    for cap, paths in ENDPOINTS.items():
        assert len(paths) == len(BUILDERS[cap]), cap
        assert cap in PRICING, cap


def test_validate_rejects_bad_inputs():
    a = DataForSEOAdapter(3_000)
    with pytest.raises(ApiError) as e:
        a.validate_input("seo.serp", {})
    assert e.value.code == "invalid_request"
    with pytest.raises(ApiError):
        a.validate_input("seo.backlinks", {"domain": "example.com", "limit": 0})
    with pytest.raises(ApiError) as e:
        a.validate_input("seo.serp", {"keyword": "x", "engine": "duckduckgo"})
    assert e.value.code == "provider_not_available"
    with pytest.raises(ApiError):
        a.validate_input("aeo.answer", {"prompt": "x", "assistant": "grok"})
    with pytest.raises(ApiError):
        a.validate_input("seo.page_audit", {"url": "example.com/pricing"})
    a.validate_input("seo.backlinks", {"domain": "example.com", "limit": 50})
    a.validate_input("aeo.answer", {"prompt": "x", "assistant": "claude"})






def test_classify_transport_errors():
    a = DataForSEOAdapter(3_000)
    assert a.classify("seo.serp", _resp(408, {})).kind == "provider_timeout"
    assert a.classify("seo.serp", _resp(429, {})).kind == "provider_rate_limited"
    bad_auth = a.classify("seo.serp", _resp(401, {"status_code": 40100}))
    assert bad_auth.kind == "provider_error" and "credentials" in bad_auth.detail
    assert a.classify("seo.serp", _resp(500, {})).kind == "provider_error"


def test_classify_task_level_errors():
    a = DataForSEOAdapter(3_000)
    invalid = {"status_code": 20000, "tasks": [{"status_code": 40501,
                                                "status_message": "Invalid Field: 'location_name'.",
                                                "result": None}]}
    o = a.classify("seo.serp", _resp(200, invalid))
    assert o.kind == "provider_error" and "40501" in o.detail and not o.billable
    limited = {"status_code": 20000, "tasks": [{"status_code": 40202,
                                                "status_message": "Too many requests.", "result": None}]}
    assert a.classify("seo.serp", _resp(200, limited)).kind == "provider_rate_limited"
    top_level = {"status_code": 40101, "status_message": "Auth error.", "tasks": []}
    assert a.classify("seo.serp", _resp(200, top_level)).kind == "provider_error"


def test_classify_no_match_rules():
    a = DataForSEOAdapter(3_000)
    no_organic = _ok({"keyword": "zzz", "items": [{"type": "people_also_ask"}]})
    o = a.classify("seo.serp", _resp(200, no_organic))
    assert o.kind == "no_match" and not o.billable
    assert a.classify("seo.serp", _resp(200, SERP_OK)).kind == "succeeded"
    assert a.classify("web.search", _resp(200, no_organic)).kind == "no_match"

    empty_kw = _ok({"seed_keyword": "zzz", "seed_keyword_data": None, "items": []})
    assert a.classify("seo.keywords", _resp(200, empty_kw)).kind == "no_match"
    seed_only = _ok({"seed_keyword": "zzz", "seed_keyword_data": {"keyword_info": {"search_volume": 10}}, "items": []})
    assert a.classify("seo.keywords", _resp(200, seed_only)).kind == "succeeded"

    empty_summary = _ok({"target": "nowhere.invalid", "backlinks": 0, "referring_domains": 0})
    assert a.classify("seo.backlinks", _resp(200, empty_summary, ROWS_OK)).kind == "no_match"
    assert a.classify("seo.backlinks", _resp(200, SUMMARY_OK, ROWS_OK)).kind == "succeeded"

    assert a.classify("seo.domain_overview", _resp(200, _ok({"target": "x", "items": [{"metrics": {"organic": {"count": 0}}}]}))).kind == "no_match"
    assert a.classify("seo.domain_overview", _resp(200, OVERVIEW_OK)).kind == "succeeded"
    assert a.classify("seo.ranked_keywords", _resp(200, _ok({"target": "x", "items": []}))).kind == "no_match"
    assert a.classify("seo.competitors", _resp(200, COMPETITORS_OK)).kind == "succeeded"
    alone = _ok({"target": "example.com", "items": COMPETITORS_OK["tasks"][0]["result"][0]["items"][:1]})
    assert a.classify("seo.competitors", _resp(200, alone)).kind == "no_match"
    assert a.classify("seo.page_audit", _resp(200, _ok({"items": [{"status_code": 0}]}))).kind == "no_match"
    assert a.classify("seo.page_audit", _resp(200, AUDIT_OK)).kind == "succeeded"

    no_mentions = a.classify("aeo.mentions", _resp(200, _ok({"total_count": 0, "items": []})))
    assert no_mentions.kind == "no_match" and no_mentions.billable
    assert a.classify("company.technologies", _resp(200, {"status_code": 20000, "tasks": [{"status_code": 20000, "result": None}]})).kind == "no_match"
    assert a.classify("company.technologies", _resp(200, TECH_OK)).kind == "succeeded"
    assert a.classify("aeo.answer", _resp(200, _ok({"items": [{"sections": [{"text": ""}]}]}))).kind == "no_match"
    assert a.classify("aeo.answer", _resp(200, AEO_OK)).kind == "succeeded"
    assert a.classify("local.places", _resp(200, _ok({"keyword": "x", "items": [{"type": "maps_paid_item"}]}))).kind == "no_match"
    assert a.classify("local.places", _resp(200, PLACES_OK)).kind == "succeeded"
    assert a.classify("news.search", _resp(200, _ok({"keyword": "x", "items": []}))).kind == "no_match"
    assert a.classify("news.search", _resp(200, NEWS_OK)).kind == "succeeded"


def test_normalize_serp_keeps_only_organic_and_flags_ai_overview():
    a = DataForSEOAdapter(3_000)
    out = a.normalize("seo.serp", _resp(200, SERP_OK))
    assert out["keyword"] == "best crm" and out["total_results"] == 123000 and out["engine"] == "google"
    assert [r["url"] for r in out["results"]] == ["https://a.com", "https://b.com"]
    assert out["results"][0] == {"position": 2, "title": "Top CRMs", "url": "https://a.com",
                                 "domain": "a.com", "snippet": "list"}
    assert out["serp_features"] == ["ai_overview", "people_also_ask"]
    assert out["ai_overview_present"] is True
    assert out["ai_overview_sources"] == ["https://a.com/guide", "https://b.com"]
    web = a.normalize("web.search", _resp(200, SERP_OK))
    assert web["query"] == "best crm" and web["results"][0]["snippet"] == "list" and "domain" not in web["results"][0]


GOTO_A = "https://google.com/goto?url=CAESaaa"
GOTO_B = "https://google.com/goto?url=CAESbbb"
GOTO_C = "https://google.com/goto?url=CAESccc"
SERP_GOTO = _ok({"keyword": "best crm", "items": [
    {"type": "ai_overview", "references": [{"url": GOTO_C}, {"url": "https://plain.com"}]},
    {"type": "organic", "rank_absolute": 1, "domain": "google.com", "title": "A", "url": GOTO_A,
     "breadcrumb": "https://www.a.com \u203a guides"},
    {"type": "organic", "rank_absolute": 2, "domain": "google.com", "title": "B", "url": GOTO_B,
     "breadcrumb": "https://b.org \u203a pricing"},
    {"type": "organic", "rank_absolute": 3, "domain": "c.com", "title": "C", "url": "https://c.com/",
     "breadcrumb": "https://c.com"},
]})


def _goto_get(asked):
    def get(url, **kw):
        asked.append(url)
        if "bbb" in url:
            raise httpx.ConnectTimeout("no answer")
        where = "https://www.a.com/guide?x=1" if "aaa" in url else "https://sources.example/doc"
        return httpx.Response(302, headers={"location": where}, request=httpx.Request("GET", url))
    return get


@pytest.mark.parametrize("capability", ["seo.serp", "web.search"])
def test_goto_links_read_back_to_the_real_page_and_domain(monkeypatch, capability):
    body, asked = json.loads(json.dumps(SERP_GOTO)), []
    monkeypatch.setattr(dfs.httpx, "get", _goto_get(asked))
    monkeypatch.setattr(DataForSEOAdapter, "_post", lambda self, path, task, auth: (200, body))
    monkeypatch.setattr(dfs, "_locate", lambda p: (p, None))
    a = DataForSEOAdapter(3_000)
    payload = {"keyword": "best crm", "query": "best crm"}
    out = a.normalize(capability, a.execute(capability, payload, None))
    assert all(u.startswith("https://www.google.com/goto?") for u in asked) and len(asked) == 3
    assert out["results"][0]["url"] == "https://www.a.com/guide?x=1"
    assert out["results"][1]["url"] == GOTO_B
    assert out["results"][2]["url"] == "https://c.com/"
    if capability == "seo.serp":
        assert [r["domain"] for r in out["results"]] == ["www.a.com", "b.org", "c.com"]
        assert out["ai_overview_sources"] == ["https://sources.example/doc", "https://plain.com"]


def test_goto_target_refuses_a_redirect_back_to_google(monkeypatch):
    monkeypatch.setattr(dfs.httpx, "get", lambda url, **kw: httpx.Response(
        302, headers={"location": "https://www.google.com/sorry/index"}, request=httpx.Request("GET", url)))
    assert dfs._goto_target(GOTO_A) is None


def test_normalize_keywords():
    a = DataForSEOAdapter(3_000)
    out = a.normalize("seo.keywords", _resp(200, KEYWORDS_OK))
    assert out["keyword"] == "crm software" and out["volume"] == 40500 and out["cpc"] == 12.4
    assert [i["keyword"] for i in out["ideas"]] == ["crm software for small business", "free crm software"]
    assert out["ideas"][1]["volume"] == 9900 and out["ideas"][1]["competition_level"] == "MEDIUM"


def test_normalize_backlinks_merges_summary_and_rows():
    a = DataForSEOAdapter(3_000)
    out = a.normalize("seo.backlinks", _resp(200, SUMMARY_OK, ROWS_OK))
    assert out["domain"] == "example.com" and out["rank"] == 512
    assert out["backlinks_total"] == 8123 and out["referring_domains"] == 640
    assert out["backlinks"][0]["domain_from"] == "blog.a.com" and out["backlinks"][0]["dofollow"] is True


def test_normalize_domain_overview():
    out = DataForSEOAdapter(0).normalize("seo.domain_overview", _resp(200, OVERVIEW_OK))
    assert out["domain"] == "example.com"
    assert out["organic"]["keywords"] == 900 and out["organic"]["traffic"] == 12345.6
    assert out["organic"]["top_3"] == 15 and out["organic"]["top_10"] == 55
    assert out["paid"]["keywords"] == 12


def test_normalize_ranked_keywords_and_competitors():
    a = DataForSEOAdapter(0)
    out = a.normalize("seo.ranked_keywords", _resp(200, RANKED_OK))
    assert out["total"] == 900 and out["keywords"][0] == {
        "keyword": "example crm", "volume": 1000, "cpc": 2.5, "competition": 0.3, "position": 3,
        "url": "https://example.com/crm", "title": "Example CRM", "traffic": 120.5}
    comp = a.normalize("seo.competitors", _resp(200, COMPETITORS_OK))
    assert len(comp["competitors"]) == 1
    rivals = [{"domain": f"r{i}.com", "intersections": 9 - i} for i in range(3)]
    unlisted = a.normalize("seo.competitors", _resp(200, _ok({"target": "example.com", "items": rivals}, {"limit": 3})))
    assert [c["domain"] for c in unlisted["competitors"]] == ["r0.com", "r1.com"]
    assert comp["competitors"][0] == {"domain": "rival.com", "shared_keywords": 150, "avg_position": 4.2,
                                      "organic_keywords": 5000, "organic_traffic": 80000.0,
                                      "shared_traffic": 2000.0}


def test_normalize_page_audit_lists_only_failing_checks():
    out = DataForSEOAdapter(0).normalize("seo.page_audit", _resp(200, AUDIT_OK))
    assert out["status_code"] == 200 and out["score"] == 88.5 and out["title"] == "Pricing"
    assert out["h1"] == ["Pricing"] and out["links"] == {"internal": 12, "external": 3}
    assert out["word_count"] == 540 and out["timing_ms"]["time_to_interactive"] == 900
    assert out["issues"] == ["duplicate_meta_tags", "low_content_rate"]


def test_normalize_technologies_flattens_groups():
    out = DataForSEOAdapter(0).normalize("company.technologies", _resp(200, TECH_OK))
    assert out["company"]["domain"] == "example.com" and out["company"]["domain_rank"] == 512
    assert out["company"]["emails"] == ["hi@example.com"]
    names = {(t["name"], t["category"], t["group"]) for t in out["technologies"]}
    assert ("React", "javascript_libraries", "web_development") in names
    assert ("Segment", "analytics", "add_ons") in names
    assert out["provider_items"] == 4


def test_normalize_aeo_answer_dedupes_sources():
    out = DataForSEOAdapter(0).normalize("aeo.answer", _resp(200, AEO_OK))
    assert out["prompt"] == "best crm for a bootstrapped startup?" and out["model"] == "gpt-4o-mini"
    assert "HubSpot" in out["answer"] and "Pipedrive" in out["answer"]
    assert [s["url"] for s in out["sources"]] == ["https://www.hubspot.com/pricing", "https://www.reddit.com/r/startups/x"]
    assert out["source_domains"] == ["hubspot.com", "reddit.com"]
    assert out["tokens"] == {"input": 20, "output": 150}


def test_normalize_places_and_news():
    a = DataForSEOAdapter(0)
    places = a.normalize("local.places", _resp(200, PLACES_OK))
    assert places["query"] == "coworking space" and len(places["places"]) == 1
    assert places["places"][0]["name"] == "Cowork Lyon" and places["places"][0]["rating"] == 4.7
    assert places["places"][0]["reviews_count"] == 128 and places["places"][0]["claimed"] is True
    news = a.normalize("news.search", _resp(200, NEWS_OK))
    assert [r["source"] for r in news["articles"]] == ["Reuters", "The Verge"]
    assert news["articles"][0]["url"] == "https://reuters.com/a"


def test_model_resolution_prefers_web_search_capable_models(monkeypatch):
    import importlib
    d = importlib.import_module("app.adapters.dataforseo")
    FreshApiError = importlib.import_module("app.errors").ApiError
    d._models_for.cache_clear()
    monkeypatch.setattr(d, "_models_for", lambda assistant: (
        ("gpt-4o-mini", False), ("gpt-4o-mini-2024-07-18", False), ("gpt-4o-search-preview", True),
        ("gpt-4o", True)))
    assert d._resolve_model("chatgpt", None) == ("gpt-4o", True)
    assert d._resolve_model("chatgpt", "gpt-4o-mini") == ("gpt-4o-mini", False)
    with pytest.raises(FreshApiError):
        d._resolve_model("chatgpt", "gpt-9")
    task = d._aeo_task({"prompt": "q", "assistant": "chatgpt", "location": "fr"})
    assert task["model_name"] == "gpt-4o" and task["web_search"] is True
    assert task["force_web_search"] is True and task["web_search_country_iso_code"] == "FR"
    monkeypatch.setattr(d, "_models_for", lambda assistant: ())
    assert d._resolve_model("perplexity", None) == ("sonar", True)
    gem = d._aeo_task({"prompt": "q", "assistant": "gemini"})
    assert gem["web_search"] is True and "force_web_search" not in gem


def test_aeo_task_resolves_country_names_and_never_sends_it_to_gemini():
    assert _aeo_task({"prompt": "x", "assistant": "chatgpt", "location": "United States"})["web_search_country_iso_code"] == "US"
    assert _aeo_task({"prompt": "x", "assistant": "claude", "location": "fr"})["web_search_country_iso_code"] == "FR"
    assert _aeo_task({"prompt": "x", "assistant": "perplexity", "location": "Lyon, France"})["web_search_country_iso_code"] == "FR"
    assert "web_search_country_iso_code" not in _aeo_task({"prompt": "x", "assistant": "gemini", "location": "US"})
    assert "web_search_country_iso_code" not in _aeo_task({"prompt": "x", "assistant": "chatgpt"})


def test_news_no_search_results_is_a_miss_not_a_fault():
    a = DataForSEOAdapter(3_000)
    empty = {"status_code": 20000, "tasks": [{"status_code": 40102, "status_message": "No Search Results.",
                                              "cost": 0, "result": None}]}
    o = a.classify("news.search", _resp(200, empty))
    assert o.kind == "no_match" and not o.billable and "40102" in o.detail






def test_chatgpt_reasoning_models_get_neither_temperature_nor_forced_search(monkeypatch):
    import importlib
    d = importlib.import_module("app.adapters.dataforseo")
    listings = {"chatgpt": (("gpt-5.5", True, True), ("gpt-4.1", True, False)),
                "claude": (("claude-sonnet-5-5", True, True),),
                "gemini": (("gemini-2.5-flash", True, True),)}
    monkeypatch.setattr(d, "_models_for", lambda assistant: listings.get(assistant, ()))
    gpt5 = d._aeo_task({"prompt": "q", "assistant": "chatgpt", "model": "gpt-5.5", "location": "US"})
    assert "temperature" not in gpt5 and "force_web_search" not in gpt5
    assert gpt5["web_search"] is True and gpt5["web_search_country_iso_code"] == "US"
    gpt4 = d._aeo_task({"prompt": "q", "assistant": "chatgpt", "model": "gpt-4.1"})
    assert gpt4["temperature"] == 0.2 and gpt4["force_web_search"] is True
    claude = d._aeo_task({"prompt": "q", "assistant": "claude", "model": "claude-sonnet-5-5"})
    assert claude["temperature"] == 0.2 and claude["force_web_search"] is True
    assert d._aeo_task({"prompt": "q", "assistant": "gemini"})["temperature"] == 0.2
    monkeypatch.setattr(d, "_models_for", lambda assistant: ())
    assert "temperature" not in d._aeo_task({"prompt": "q", "assistant": "chatgpt", "model": "gpt-5-mini"})
    assert "temperature" not in d._aeo_task({"prompt": "q", "assistant": "chatgpt", "model": "o3"})
    assert d._aeo_task({"prompt": "q", "assistant": "chatgpt", "model": "gpt-4o"})["temperature"] == 0.2


def test_aeo_answer_leaves_out_the_reasoning_summary():
    body = _ok({"model_name": "gpt-5-mini", "web_search": True, "items": [
        {"type": "reasoning", "sections": [{"type": "summary_text", "text": "Maybe Clay, maybe Apollo."}]},
        {"type": "message", "sections": [{"type": "text", "text": "Use HubSpot.", "annotations": None}]}]},
        data={"user_prompt": "q", "model_name": "gpt-5-mini"})
    assert DataForSEOAdapter(0).normalize("aeo.answer", _resp(200, body))["answer"] == "Use HubSpot."


def test_aeo_answer_asks_for_room_for_a_whole_answer():
    for assistant in ASSISTANTS:
        assert _aeo_task({"prompt": "q", "assistant": assistant})["max_output_tokens"] == 2048
