
import pytest

from app.adapters import dataforseo as d
from app.adapters import dataforseo_locations as L
from app.adapters.base import RawProviderResponse
from app.errors import ApiError

PT = ({"code": 2620, "name": "Portugal", "type": "Country"},
      {"code": 20819, "name": "Lisbon,Portugal", "type": "Region"},
      {"code": 1011012, "name": "Lisbon,Lisbon,Portugal", "type": "City"},
      {"code": 1011020, "name": "Porto,Porto,Portugal", "type": "City"})
US = ({"code": 2840, "name": "United States", "type": "Country"},
      {"code": 21144, "name": "Illinois,United States", "type": "Region"},
      {"code": 21167, "name": "New York,United States", "type": "Region"},
      {"code": 1016367, "name": "Springfield,Illinois,United States", "type": "City"},
      {"code": 1016401, "name": "Springfield,Missouri,United States", "type": "City"},
      {"code": 1023191, "name": "New York,New York,United States", "type": "City"})
CH = ({"code": 2756, "name": "Switzerland", "type": "Country"},
      {"code": 1003297, "name": "Zurich,Zurich,Switzerland", "type": "City"})
LISTS = {"PT": PT, "US": US, "CH": CH}
LABS = {2620: {"name": "Portugal", "iso": "PT", "languages": {"google": ("pt",)}},
        2840: {"name": "United States", "iso": "US", "languages": {"google": ("en", "es"), "bing": ("en",)}},
        2756: {"name": "Switzerland", "iso": "CH", "languages": {"google": ("de", "fr", "it")}},
        2376: {"name": "Israel", "iso": "IL", "languages": {"google": ("he", "ar")}},
        2158: {"name": "Taiwan", "iso": "TW", "languages": {"google": ("zh-TW",)}}}
MENTIONS = {2620: {"name": "Portugal", "iso": "", "languages": {"google": ("pt",)}},
            2840: {"name": "United States", "iso": "", "languages": {"google": ("en", "es"), "chat_gpt": ("en",)}}}
MARKETS = {"labs": LABS, "mentions": MENTIONS}


@pytest.fixture(autouse=True)
def listing(monkeypatch):
    monkeypatch.setattr(L, "_country_locations", lambda iso: LISTS.get(iso, ()))
    monkeypatch.setattr(d, "market_list", lambda family: {})


def test_country_aliases_and_codes():
    assert L.country_iso("Portugal") == "PT" and L.country_iso("pt") == "PT"
    assert L.country_iso("USA") == L.country_iso("United States") == L.country_iso("États-Unis") == "US"
    assert L.country_iso("UK") == L.country_iso("England") == "GB"
    assert L.country_iso("Schweiz") == "CH" and L.country_iso("Atlantis") is None


def test_city_country_resolves_to_the_city_code():
    loc = L.resolve("Lisbon, Portugal")
    assert (loc.code, loc.type, loc.matched, loc.country_code) == (1011012, "City", True, 2620)
    assert L.resolve("Lisbon Portugal").code == 1011012
    assert L.resolve("lisboa, PT") is not None and L.resolve("lisboa, PT").matched is False
    assert L.resolve("Zürich, Schweiz").code == 1003297


def test_country_alone_and_unknown_text():
    assert L.resolve("Portugal").code == 2620 and L.resolve("Portugal").type == "Country"
    assert L.resolve("us").code == 2840
    assert L.resolve("Atlantis, Narnia") is None and L.resolve("") is None


def test_region_disambiguates_and_cities_beat_regions():
    assert L.resolve("Springfield, Illinois, United States").code == 1016367
    assert L.resolve("Springfield, Missouri, USA").code == 1016401
    assert L.resolve("Springfield, USA").code == 1016367
    assert L.resolve("New York, US").code == 1023191


def test_listing_failure_degrades_to_the_country_name(monkeypatch):
    monkeypatch.setattr(L, "_country_locations", lambda iso: ())
    loc = L.resolve("Lisbon, Portugal")
    assert (loc.code, loc.name, loc.matched) == (None, "Portugal", False)
    payload, loc = d._locate({"keyword": "x", "location": "Lisbon, Portugal"})
    assert payload["location"] == "Portugal" and d._serp_task(payload)["location_name"] == "Portugal"


def test_locate_leaves_codes_and_unknown_text_alone():
    assert d._locate({"location": "2250"}) == ({"location": "2250"}, None)
    assert d._locate({"location": "Atlantis, Narnia"}) == ({"location": "Atlantis, Narnia"}, None)
    assert d._locate({"keyword": "x"}) == ({"keyword": "x"}, None)
    payload, loc = d._locate({"keyword": "x", "location": "Lisbon, Portugal"})
    assert payload["location"] == "1011012" and d._serp_task(payload)["location_code"] == 1011012


def _ok(items):
    return {"status_code": 20000, "tasks": [{"status_code": 20000, "cost": 0.002,
                                             "result": [{"keyword": "coffee", "items": items}]}]}


REJECTED = {"status_code": 20000, "tasks": [{"status_code": 40501, "status_message": "Invalid Field: 'location_name'.",
                                             "cost": 0, "result": None}]}


def test_execute_retries_once_at_country_level_when_the_city_is_refused(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "false")
    calls = []

    def fake_post(self, path, task, auth):
        calls.append(task)
        return 200, (REJECTED if task.get("location_code") == 1011012 else _ok([
            {"type": "organic", "rank_absolute": 1, "title": "t", "url": "https://a.pt", "domain": "a.pt"}]))
    monkeypatch.setattr(d.DataForSEOAdapter, "_post", fake_post)
    adapter = d.DataForSEOAdapter(6_000)
    resp = adapter.execute("seo.serp", {"keyword": "coffee", "location": "Lisbon, Portugal"}, None)
    assert [c.get("location_code") for c in calls] == [1011012, 2620]
    assert resp.payload["location"]["location_code"] == 2620 and resp.payload["location"]["matched"] is False
    assert adapter.classify("seo.serp", resp).kind == "succeeded"
    out = adapter.normalize("seo.serp", resp)
    assert out["location_resolved"]["location_name"] == "Portugal" and out["results"][0]["domain"] == "a.pt"


def test_execute_resolves_once_and_reports_the_place(monkeypatch):
    calls = []
    monkeypatch.setattr(d.DataForSEOAdapter, "_post",
                        lambda self, path, task, auth: (calls.append(task) or (200, _ok([]))))
    adapter = d.DataForSEOAdapter(6_000)
    resp = adapter.execute("news.search", {"query": "coffee", "location": "Porto, Portugal"}, None)
    assert calls[0]["location_code"] == 1011020 and "location_name" not in calls[0]
    assert resp.payload["location"] == {"input": "Porto, Portugal", "location_code": 1011020,
                                        "location_name": "Porto,Porto,Portugal", "location_type": "City",
                                        "matched": True, "language_code": None}


LANG_REJECTED = {"status_code": 20000, "tasks": [{"status_code": 40501, "status_message": "Invalid Field: 'language_code'.",
                                                  "cost": 0, "result": None}]}


def test_execute_falls_back_to_the_countrys_language_when_english_is_refused(monkeypatch):
    calls = []

    def fake_post(self, path, task, auth):
        calls.append(task)
        if task.get("language_code") == "en":
            return 200, LANG_REJECTED
        if task.get("location_code") == 1011012:
            return 200, REJECTED
        return 200, _ok([{"keyword": "software crm", "keyword_info": {"search_volume": 10}}])
    monkeypatch.setattr(d.DataForSEOAdapter, "_post", fake_post)
    adapter = d.DataForSEOAdapter(25_000)
    resp = adapter.execute("seo.keywords", {"keyword": "crm software", "location": "Lisbon, Portugal", "limit": 5}, None)
    assert [(c.get("location_code"), c.get("language_code")) for c in calls] == [
        (1011012, "en"), (1011012, "pt"), (2620, "pt")]
    loc = resp.payload["location"]
    assert (loc["location_code"], loc["matched"], loc["language_code"]) == (2620, False, "pt")
    assert adapter.classify("seo.keywords", resp).kind == "succeeded"


def test_labs_gets_the_country_and_its_language_on_the_first_call(monkeypatch):
    monkeypatch.setattr(d, "market_list", MARKETS.get)
    calls = []
    monkeypatch.setattr(d.DataForSEOAdapter, "_post", lambda self, path, task, auth: (calls.append(task) or (200, _ok(
        [{"domain": "b.pt", "avg_position": 3, "intersections": 4}]))))
    adapter = d.DataForSEOAdapter(21_000)
    resp = adapter.execute("seo.competitors", {"domain": "a.pt", "location": "Lisbon, Portugal"}, None)
    assert [(c.get("location_code"), c.get("language_code")) for c in calls] == [(2620, "pt")]
    loc = resp.payload["location"]
    assert (loc["location_code"], loc["matched"], loc["language_code"]) == (2620, False, "pt")
    assert adapter.classify("seo.competitors", resp).kind == "succeeded"


@pytest.mark.parametrize("given, sent, reported", [
    ({"location": "Portugal"}, (2620, "pt"), "pt"),
    ({"location": "Portugal", "language": "en"}, (2620, "pt"), "pt"),
    ({"location": "2620"}, (2620, "pt"), "pt"),
    ({"location": "Switzerland"}, (2756, "de"), "de"),
    ({"location": "2376"}, (2376, "he"), "he"),
    ({"location": "2158"}, (2158, "zh-TW"), "zh-TW"),
    ({"location": "United States"}, (2840, "en"), None),
    ({"location": "Switzerland", "language": "fr"}, (2756, "fr"), None),
    ({}, (None, "en"), None),
])
def test_labs_market_pairs(monkeypatch, given, sent, reported):
    monkeypatch.setattr(d, "market_list", MARKETS.get)
    calls = []
    monkeypatch.setattr(d.DataForSEOAdapter, "_post",
                        lambda self, path, task, auth: (calls.append(task) or (200, _ok([]))))
    resp = d.DataForSEOAdapter(21_000).execute("seo.ranked_keywords", {"domain": "a.com", **given}, None)
    assert [(c.get("location_code"), c.get("language_code")) for c in calls] == [sent]
    assert "language_name" not in calls[0]
    assert (resp.payload.get("location") or {}).get("language_code") == reported


def test_only_labs_capabilities_consult_the_labs_list(monkeypatch):
    monkeypatch.setattr(d, "market_list", lambda family: pytest.fail("the SERP family takes any place and language"))
    calls = []
    monkeypatch.setattr(d.DataForSEOAdapter, "_post",
                        lambda self, path, task, auth: (calls.append(task) or (200, _ok([]))))
    d.DataForSEOAdapter(6_000).execute("seo.serp", {"keyword": "coffee", "location": "Lisbon, Portugal"}, None)
    assert (calls[0]["location_code"], calls[0]["language_code"]) == (1011012, "en")
    assert d.LABS == {"seo.keywords", "seo.domain_overview", "seo.ranked_keywords", "seo.competitors"}


class _Listing:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


def test_a_market_the_list_does_not_hold_is_refused_before_the_call(monkeypatch):
    monkeypatch.setattr(d, "market_list", MARKETS.get)
    monkeypatch.setattr(d.DataForSEOAdapter, "_post", lambda *a: pytest.fail("the provider must not be asked"))
    adapter = d.DataForSEOAdapter(21_000)
    for capability, given, said in [
        ("seo.competitors", {"domain": "a.com", "location": "Portugal", "language": "de"},
         "dataforseo holds Portugal in pt for seo.competitors; not 'de'."),
        ("seo.competitors", {"domain": "a.com", "location": "1011012"},
         "dataforseo serves seo.competitors in 5 countries; location 1011012 is not one of them."),
        ("aeo.mentions", {"domain": "a.com", "platform": "chatgpt", "location": "Lisbon, Portugal"},
         "dataforseo serves aeo.mentions on chatgpt for United States only; Portugal is not one of them."),
        ("aeo.mentions", {"domain": "a.com", "platform": "chatgpt", "language": "es"},
         "dataforseo holds United States in en for aeo.mentions on chatgpt; not 'es'."),
    ]:
        with pytest.raises(ApiError) as refused:
            adapter.execute(capability, given, None)
        assert refused.value.message == said


@pytest.mark.parametrize("given, sent, reported", [
    ({"platform": "chatgpt"}, (None, "en"), None),
    ({"platform": "chatgpt", "location": "United States"}, (2840, "en"), None),
    ({"location": "Lisbon, Portugal"}, (2620, "pt"), "pt"),
    ({"location": "United States", "language": "es"}, (2840, "es"), None),
])
def test_mentions_market_pairs(monkeypatch, given, sent, reported):
    monkeypatch.setattr(d, "market_list", MARKETS.get)
    calls = []
    monkeypatch.setattr(d.DataForSEOAdapter, "_post",
                        lambda self, path, task, auth: (calls.append(task) or (200, _ok([]))))
    resp = d.DataForSEOAdapter(175_000).execute("aeo.mentions", {"domain": "a.com", **given}, None)
    assert [(c.get("location_code"), c.get("language_code")) for c in calls] == [sent]
    assert (resp.payload.get("location") or {}).get("language_code") == reported


def test_market_list_reads_each_listing_once_and_retries_a_failure_later(monkeypatch):
    monkeypatch.setattr(L, "_MARKETS", {})
    monkeypatch.setattr(L, "_markets_failed_at", {})
    clock = [3.0]
    monkeypatch.setattr(L.time, "monotonic", lambda: clock[0])
    answers = [RuntimeError("down"), _Listing({"tasks": [{"result": [
        {"location_code": 2056, "location_name": "Belgium", "country_iso_code": "BE", "available_languages": [
            {"available_sources": ["google"], "language_code": "fr", "keywords": 31},
            {"available_sources": ["google"], "language_code": "nl", "keywords": 76},
            {"available_sources": ["amazon"], "language_code": "en", "keywords": 99}]},
        {"location_code": 2999, "location_name": "Nowhere", "available_languages": []}]}]}),
        _Listing({"tasks": [{"result": [
            {"location_code": 2840, "location_name": "United States", "available_languages": [
                {"available_platforms": ["google"], "language_code": "es", "responses_count": 3},
                {"available_platforms": ["google", "chat_gpt"], "language_code": "en", "responses_count": 178}]}]}]})]
    urls = []

    def fake_get(url, **kwargs):
        urls.append(url)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(L.httpx, "get", fake_get)
    assert L.market_list("labs") == {} and L.market_list("labs") == {} and len(urls) == 1
    clock[0] += L.MARKETS_RETRY_S + 1
    assert L.market_list("labs") == {2056: {"name": "Belgium", "iso": "BE",
                                            "languages": {"google": ("nl", "fr"), "amazon": ("en",)}}}
    assert L.market_list("labs") and len(urls) == 2 and urls[0].endswith("/dataforseo_labs/locations_and_languages")
    assert L.market_list("mentions") == {2840: {"name": "United States", "iso": "",
                                                "languages": {"google": ("en", "es"), "chat_gpt": ("en",)}}}
    assert len(urls) == 3 and urls[2].endswith("/ai_optimization/llm_mentions/locations_and_languages")


def test_an_explicit_language_is_never_replaced(monkeypatch):
    calls = []
    monkeypatch.setattr(d.DataForSEOAdapter, "_post",
                        lambda self, path, task, auth: (calls.append(task) or (200, LANG_REJECTED)))
    adapter = d.DataForSEOAdapter(25_000)
    resp = adapter.execute("seo.keywords", {"keyword": "crm", "location": "Portugal", "language": "de"}, None)
    assert [c.get("language_code") for c in calls] == ["de"]
    assert adapter.classify("seo.keywords", resp).kind == "provider_error"


def test_aeo_answer_keeps_its_two_letter_country(monkeypatch):
    calls = []
    monkeypatch.setattr(d, "_models_for", lambda assistant: (("gpt-4o", True),))
    monkeypatch.setattr(d.DataForSEOAdapter, "_post",
                        lambda self, path, task, auth: (calls.append(task) or (200, {"status_code": 20000, "tasks": []})))
    d.DataForSEOAdapter(50_000).execute("aeo.answer", {"prompt": "q", "assistant": "chatgpt", "location": "pt"}, None)
    assert calls[0]["web_search_country_iso_code"] == "PT" and "location_code" not in calls[0]
