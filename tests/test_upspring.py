import pytest

import app.adapters.upspring as up
from app.adapters.base import RawProviderResponse
from app.errors import ApiError

pytestmark = pytest.mark.usefixtures("reference_rate")


class _Resp:
    def __init__(self, status_code, body):
        self.status_code, self._body, self.content, self.text = status_code, body, b"x", ""

    def json(self):
        return self._body


def _alexandria(capability: str, item: dict) -> dict:
    return {"success": True, "data": {"alexandria": [{"provider": "upspring", "capability": capability, **item}]}}


AD = {"id": "ad1", "advertiser": {"id": "123", "name": "Allbirds"}, "media_type": "video", "is_active": True,
      "one_line": "Founder UGC on comfort", "hook_text": "I wore these for 30 days", "strength": 4,
      "ad_library_url": "https://www.facebook.com/ads/library/?id=1", "countries": ["US"]}
BRIEF = {"id": "123", "name": "Allbirds", "status": "ready", "domain": "allbirds.com", "vertical": "apparel",
         "grades_by_country": {"US": {"spend": "A", "traffic": "B"}}, "top_ads": [AD]}


@pytest.fixture
def calls(monkeypatch):
    sent = type("Sent", (list,), {})()
    sent.answer = _alexandria("ads/search", {"creditsCost": 25, "data": [AD], "meta": {"next_cursor": "c2", "note": ""}})
    monkeypatch.setattr(up.get_settings(), "firecrawl_api_key", "fc-key", raising=False)

    def post(url, json=None, headers=None, **kw):
        sent.append((url, json, headers))
        return sent.answer if isinstance(sent.answer, _Resp) else _Resp(200, sent.answer)
    monkeypatch.setattr(up.httpx, "post", post)
    return sent


def _run(capability, payload):
    a = up.UpspringAdapter(0)
    a.validate_input(capability, payload)
    r = a.execute(capability, payload, None)
    return a, r, a.classify(capability, r)


def test_creatives_sends_the_brief_and_filters_on_the_firecrawl_key(calls):
    a, r, outcome = _run("ads.creatives", {"query": "UGC sneakers", "countries": ["us", "gb"], "is_active": True,
                                           "funnel": "awareness,conversion", "limit": 500, "include_media": True})
    url, body, headers = calls[0]
    assert url.endswith("/scrape") and headers["Authorization"] == "Bearer fc-key"
    assert body == {"alexandria": {"provider": "upspring", "capability": "ads/search",
                                   "options": {"q": "UGC sneakers", "countries": "US,GB", "is_active": "true",
                                               "funnel": ["awareness", "conversion"], "include": "media", "limit": 100}}}
    assert outcome.kind == "succeeded" and outcome.billable
    assert a.cost("ads.creatives", {}, r) == (round(25 * up.CREDIT_USD * 1_000_000), "measured")
    out = a.normalize("ads.creatives", r)
    assert out["ads"] == [AD] and out["next_cursor"] == "c2" and out["count"] == 1


def test_an_empty_page_is_a_free_miss(calls):
    calls.answer = _alexandria("ads/search", {"creditsCost": 0, "data": []})
    a, r, outcome = _run("ads.creatives", {"query": "nothing"})
    assert outcome.kind == "no_match" and not outcome.billable
    assert a.cost("ads.creatives", {}, r)[0] == 0


def test_advertiser_brief_by_domain(calls):
    calls.answer = _alexandria("advertisers/by-domain", {"creditsCost": 50, "data": BRIEF})
    a, r, outcome = _run("ads.advertiser", {"domain": "https://www.Allbirds.com/shoes", "country": "us"})
    assert calls[0][1]["alexandria"]["options"] == {"domain": "allbirds.com", "sync": "true", "country": "US"}
    assert outcome.billable and a.normalize("ads.advertiser", r)["advertiser"]["grades_by_country"]["US"]["spend"] == "A"


@pytest.mark.parametrize("state", ["pending", "unavailable"])
def test_pending_or_unavailable_advertiser_is_free(calls, state):
    calls.answer = _alexandria("advertisers/by-domain", {"data": {"domain": "x.com", "status": state, "refetch_after": "60s"}})
    a, r, outcome = _run("ads.advertiser", {"domain": "x.com"})
    assert outcome.kind == "no_match" and not outcome.billable and a.cost("ads.advertiser", {}, r)[0] == 0


def test_not_found_error_is_a_free_miss(calls):
    calls.answer = _alexandria("advertisers/similar", {"error": {"code": "not_found", "message": "no advertiser", "status": 404}})
    _, _, outcome = _run("ads.similar_advertisers", {"advertiser_id": "999"})
    assert outcome.kind == "no_match" and not outcome.billable


def test_breakdown_and_landing_pages_options(calls):
    calls.answer = _alexandria("ads/breakdown", {"creditsCost": 25, "data": [{"id": "ugc", "label": "UGC", "share": 0.4}]})
    a, r, outcome = _run("ads.breakdown", {"group_by": "hook_archetype", "vertical": ["beauty"], "recency_days": 900})
    assert calls[-1][1]["alexandria"]["options"] == {"group_by": "hook_archetype", "vertical": ["beauty"], "recency_days": 365}
    assert outcome.billable and a.normalize("ads.breakdown", r)["groups"][0]["share"] == 0.4
    calls.answer = _alexandria("ads/landing-pages", {"creditsCost": 25, "data": [{"page_id": "p1", "url": "https://a.com"}]})
    _run("ads.landing_pages", {"advertiser_id": "123", "sort": "share", "active_only": False, "limit": 80})
    assert calls[-1][1]["alexandria"]["options"] == {"advertiser_id": "123", "sort": "share", "active": "all", "limit": 50}


@pytest.mark.parametrize("capability,payload", [
    ("ads.advertiser", {"domain": "nodot"}),
    ("ads.creatives", {"query": " "}),
    ("ads.breakdown", {"group_by": "colour"}),
    ("ads.similar_advertisers", {}),
    ("ads.similar_advertisers", {"advertiser_id": "1", "match_on": "vibes"}),
    ("ads.landing_pages", {"sort": "best"}),
])
def test_bad_input_is_refused_before_a_call(capability, payload):
    with pytest.raises(ApiError):
        up.UpspringAdapter(0).validate_input(capability, payload)


def test_firecrawl_refusal_is_not_billed():
    r = RawProviderResponse(402, {"error": "insufficient credits"}, 10)
    assert up.UpspringAdapter(0).classify("ads.creatives", r).kind == "provider_error"


def test_wired_dark_until_smoked():
    from app.adapters import wired_capabilities
    from app.catalog import CAPABILITIES, PROVIDERS, effective_status, is_listed
    from app.executor import RAW_COST_FIELDS
    assert wired_capabilities("upspring") == set(up.ROUTES)
    assert PROVIDERS["upspring"]["account"] == "pending" and RAW_COST_FIELDS["upspring"] == ("creditsCost",)
    for cap in up.ROUTES:
        assert not is_listed(cap) and effective_status(cap) == "coming_soon"
        assert CAPABILITIES[cap]["offers"][0]["price_micro"] == up.PRICING[cap]["base"]
    assert tuple(CAPABILITIES["ads.breakdown"]["input_schema"]["properties"]["group_by"]["enum"]) == up.GROUP_BY
