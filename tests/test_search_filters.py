
from datetime import date

import pytest

from app import search_filters as sf
from app.adapters import apify, dataforseo, exa, firecrawl
from app.adapters.base import RawProviderResponse
from app.errors import ApiError

pytestmark = pytest.mark.usefixtures("reference_rate")


def test_operators_in_the_query_become_filters():
    f = sf.parse("web.search", {"query": "site:ssc.spaceforce.mil  contract award after:2026-09-01 before:2026-10-01"})
    assert f.query == "contract award"
    assert f.domains == ["ssc.spaceforce.mil"]
    assert (f.start, f.end) == (date(2026, 9, 1), date(2026, 10, 1))


def test_fields_and_operators_merge_and_domains_are_cleaned():
    f = sf.parse("web.search", {"query": "launch site:diu.mil", "include_domains": ["https://www.SpaceForce.mil/news", "diu.mil"]})
    assert f.domains == ["spaceforce.mil", "diu.mil"] and f.query == "launch"


def test_exclusions_stay_in_the_query_and_no_filter_means_none():
    assert sf.parse("web.search", {"query": "crm -site:reddit.com"}) is None
    assert sf.parse("seo.serp", {"query": "site:diu.mil"}) is None


@pytest.mark.parametrize("payload,field", [
    ({"query": "x", "include_domains": ["not a domain"]}, "include_domains"),
    ({"query": "x", "include_domains": 5}, "include_domains"),
    ({"query": "x", "start_date": "last week"}, "start_date"),
    ({"query": "x", "start_date": "2026-10-02", "end_date": "2026-10-01"}, "start_date"),
    ({"query": "x", "include_domains": [f"d{i}.mil" for i in range(11)]}, "include_domains"),
])
def test_malformed_filters_are_refused(payload, field):
    with pytest.raises(ApiError) as e:
        sf.parse("web.search", payload)
    assert e.value.code == "invalid_request" and field in e.value.message


def test_google_query_keeps_the_operators_when_the_words_are_cut():
    p = {"query": "a" * 600, "include_domains": ["ssc.spaceforce.mil", "spaceforce.mil"],
         "start_date": "2026-09-01", "end_date": "2026-09-30"}
    q = sf.google_query(p, max_len=500)
    assert q == "a" * 500 + " (site:ssc.spaceforce.mil OR site:spaceforce.mil) after:2026-08-31 before:2026-10-01"
    assert sf.google_query({"query": "plain words"}) == "plain words"


def test_screen_removes_off_domain_and_out_of_range_rows_and_keeps_undated():
    f = sf.parse("web.search", {"query": "award", "include_domains": ["spaceforce.mil"], "start_date": "2026-09-01"})
    result = {"query": "", "results": [
        {"url": "https://www.ssc.spaceforce.mil/News/1", "published_at": "2026-09-15T00:00:00.000Z"},
        {"url": "https://www.army.mil/article/2", "published_at": "2026-09-15"},
        {"url": "https://spaceforce.mil/old", "published_at": "2025-01-02"},
        {"url": "https://spaceforce.mil/undated"},
        {"url": "https://notspaceforce.mil/x"},
    ]}
    out = sf.apply(result, f, "exa")
    assert [r["url"] for r in out["results"]] == ["https://www.ssc.spaceforce.mil/News/1", "https://spaceforce.mil/undated"]
    assert out["filters"] == {"include_domains": ["spaceforce.mil"], "start_date": "2026-09-01", "end_date": None,
                              "upstream": "native", "removed_off_domain": 2, "removed_out_of_range": 1,
                              "kept_undated": 1}


P = {"query": "site:ssc.spaceforce.mil contract award", "start_date": "2026-09-01", "limit": 5}


def test_exa_filters_at_the_source():
    body = exa._body(P)
    assert body["query"] == "contract award" and body["includeDomains"] == ["ssc.spaceforce.mil"]
    assert body["startPublishedDate"] == "2026-09-01T00:00:00.000Z" and "endPublishedDate" not in body
    assert "includeDomains" not in exa._body({"query": "plain"})


def test_google_routes_get_operators_and_dataforseo_quotes_them():
    expected = "contract award site:ssc.spaceforce.mil after:2026-08-31"
    assert firecrawl._body("web.search", P)["query"] == expected
    assert dataforseo._web_search_task(P)["keyword"] == expected
    assert apify._web_search_input(P)["queries"] == expected
    a = dataforseo.DataForSEOAdapter(price_micro=0)
    plain = a.quote("web.search", {"query": "contract award"}).price_micro
    assert a.quote("web.search", {"query": "contract award", "include_domains": ["diu.mil"]}).price_micro == plain * 5
    assert dataforseo._serp_task({"keyword": "site:diu.mil x"})["keyword"] == "site:diu.mil x"


def test_exa_normalized_rows_screen_on_their_dates():
    a = exa.ExaAdapter(price_micro=0)
    resp = RawProviderResponse(200, {"results": [
        {"url": "https://www.ssc.spaceforce.mil/a", "publishedDate": "2026-09-10T00:00:00.000Z"},
        {"url": "https://www.ssc.spaceforce.mil/b", "publishedDate": "2026-08-10T00:00:00.000Z"}]}, 10)
    out = sf.apply(a.normalize("web.search", resp), sf.parse("web.search", P), "exa")
    assert [r["url"] for r in out["results"]] == ["https://www.ssc.spaceforce.mil/a"]


def _run(s, inp, **kw):
    return s["client"].post("/v1/run", json={"capability": "web.search", "input": inp, **kw}, headers=s["headers"])


def _ignoring(monkeypatch, providers):
    from app import executor
    original = executor.get_adapter

    def adapter_for(provider, capability):
        a = original(provider, capability)
        if provider in providers:
            fab = a._fabricate
            a._fabricate = lambda cap, p: fab(cap, {"query": "off target", "limit": p.get("limit")})
        return a
    monkeypatch.setattr(executor, "get_adapter", adapter_for)


def test_a_filtered_run_returns_only_the_domain_and_says_so(signed_up):
    r = _run(signed_up, {"query": "site:ssc.spaceforce.mil contract award", "limit": 3})
    body = r.json()
    assert r.status_code == 200 and body["status"] == "succeeded", body
    assert body["result"]["results"] and all("ssc.spaceforce.mil" in x["url"] for x in body["result"]["results"])
    assert body["result"]["filters"]["include_domains"] == ["ssc.spaceforce.mil"]


def test_bad_filter_input_fails_before_any_charge(signed_up):
    r = _run(signed_up, {"query": "award", "start_date": "2026-13-40"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"




def test_when_every_provider_ignores_the_filter_the_miss_explains_itself(signed_up, monkeypatch):
    _ignoring(monkeypatch, {"dataforseo", "apify", "firecrawl"})
    body = _run(signed_up, {"query": "contract award", "include_domains": ["ssc.spaceforce.mil"], "limit": 3}).json()
    assert body["status"] == "no_match", body
    assert body["billing"]["charged"] == "0"
    assert "ssc.spaceforce.mil" in body["error"]["message"] and "routing.provider exa" in body["error"]["message"]


def test_a_watch_keeps_its_filters_on_refresh(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/watch", json={"name": "SSC awards", "capability": "web.search",
                                  "input": {"query": "contract award", "include_domains": ["ssc.spaceforce.mil"], "limit": 3}},
               headers=h)
    assert r.status_code == 201, r.text
    new = r.json()["changes"]["new"]
    assert len(new) == 3 and all("ssc.spaceforce.mil" in x["url"] for x in new)
    again = c.post(f"/v1/watch/{r.json()['watch']['watch_id']}/refresh", headers=h).json()
    assert again["changes"]["counts"]["unchanged"] == 3
