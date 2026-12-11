
import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")


@pytest.mark.parametrize('platform,cap', [('x', '0.008'), ('reddit', '0.024'), ('facebook', '0.070')])
def test_goss_search_skips_hackernews_provider(signed_up, monkeypatch, platform, cap):
    from app import executor
    from app.adapters.hnsearch import HackerNewsAdapter
    from app.routing import RouteChoice

    original = executor.get_adapter
    monkeypatch.setattr(executor, 'get_adapter', lambda provider, capability:
                        HackerNewsAdapter() if provider == 'hnsearch' else original(provider, capability))
    monkeypatch.setattr(executor, 'rank', lambda *a, **k: [
        RouteChoice('hnsearch', 2000, 'test', True),
        RouteChoice('apify', 600, 'test', True),
    ])
    response = signed_up['client'].post('/v1/run', json={
        'capability': 'social.search',
        'input': {'platform': platform, 'query': 'crm', 'limit': 10},
        'routing': {'provider': 'auto', 'strategy': 'best_value', 'max_cost': cap},
    }, headers=signed_up['headers'])
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['status'] == 'succeeded', result
    assert result['provider'] == 'apify'
    assert [attempt['provider'] for attempt in result['attempts']] == ['apify']
    assert float(result['billing']['charged']) <= float(cap)
    assert wallet(signed_up)['reserved'] == '0'


def wallet(s):
    return s["client"].get("/v1/wallet", headers=s["headers"]).json()


def serp(s, keyword, **kw):
    body = {"capability": "seo.serp", "input": {"keyword": keyword}}
    body.update(kw)
    return s["client"].post("/v1/run", json=body, headers=s["headers"]).json()






def test_email_person_enrich_skips_the_linkedin_only_route(signed_up, monkeypatch):
    from app import executor
    from app.adapters.apify import ApifyAdapter
    from app.routing import RouteChoice

    original = executor.get_adapter
    monkeypatch.setattr(executor, "get_adapter", lambda provider, capability:
                        ApifyAdapter(6000) if provider == "apify" else original(provider, capability))
    monkeypatch.setattr(executor, "rank", lambda *a, **k: [
        RouteChoice("apify", 6000, "test", True),
        RouteChoice("apollo", 36000, "test", True),
    ])
    r = signed_up["client"].post("/v1/run", json={
        "capability": "person.enrich", "input": {"email": "jane.doe@usace.army.mil"},
        "routing": {"max_cost": "0.05"}}, headers=signed_up["headers"]).json()
    assert r["status"] == "succeeded", r
    assert r["provider"] == "apollo"
    assert [a["provider"] for a in r["attempts"]] == ["apollo"]
    assert wallet(signed_up)["reserved"] == "0"




def test_timeout_falls_through(signed_up):
    r = serp(signed_up, "timeout:dataforseo best crm")
    assert r["status"] == "succeeded" and r["provider"] == "apify"
    assert [a["outcome"] for a in r["attempts"]] == ["provider_timeout", "succeeded"]


def test_all_providers_fail_charges_nothing(signed_up):
    r = serp(signed_up, "fail:dataforseo fail:apify crm")
    assert r["status"] == "failed"
    assert r["billing"]["charged"] == "0"
    assert len(r["attempts"]) == 2
    w = wallet(signed_up)
    assert w["balance"] == "1" and w["reserved"] == "0"


def test_error_then_no_match_reports_no_match(signed_up):
    r = serp(signed_up, "fail:dataforseo nomatch:apify crm")
    assert r["status"] == "no_match"
    assert r["billing"]["charged"] == "0"
    assert [a["outcome"] for a in r["attempts"]] == ["provider_error", "no_match"]
    assert wallet(signed_up)["balance"] == "1"


def test_generic_hook_still_fails_every_provider(signed_up):
    r = serp(signed_up, "fail everywhere")
    assert r["status"] == "failed" and r["billing"]["charged"] == "0"
    assert {a["outcome"] for a in r["attempts"]} == {"provider_error"}
    assert len(r["attempts"]) == 2


def test_allow_fallback_false_stops_after_first_provider(signed_up):
    r = serp(signed_up, "fail:dataforseo crm",
             routing={"provider": "auto", "strategy": "best_value", "allow_fallback": False})
    assert r["status"] == "failed"
    assert [a["provider"] for a in r["attempts"]] == ["dataforseo"]
    assert wallet(signed_up)["balance"] == "1"


def test_pinned_provider_never_waterfalls(signed_up):
    r = serp(signed_up, "fail:apify crm", routing={"provider": "apify"})
    assert r["status"] == "failed"
    assert [a["provider"] for a in r["attempts"]] == ["apify"]
    assert r["routing_reason"] == "provider pinned by request"




def test_unknown_verdict_is_free(signed_up):
    r = signed_up["client"].post("/v1/run", json={
        "capability": "contact.verify", "input": {"email": "nomatch@x.com"}},
        headers=signed_up["headers"]).json()
    assert r["status"] == "no_match"
    assert r["billing"]["charged"] == "0"
    assert wallet(signed_up)["balance"] == "1"




def _icypeas_reads_probable(monkeypatch, order):
    from app import executor
    from app.adapters.base import RawProviderResponse
    from app.adapters.icypeas import IcypeasAdapter
    from app.routing import RouteChoice

    icypeas = IcypeasAdapter(2000)
    row = {"_id": "s1", "status": "DEBITED", "results": {"emails": [
        {"email": "ada@acme.com", "certainty": "probable", "mxRecords": [], "mxProvider": "google"}]}}
    icypeas.execute = lambda *a: RawProviderResponse(200, {"success": True, "item": row, "search_id": "s1",
                                                           "query": {"email": "ada@acme.com"}}, 10)
    original = executor.get_adapter
    monkeypatch.setattr(executor, "get_adapter", lambda provider, capability:
                        icypeas if provider == "icypeas" else original(provider, capability))
    monkeypatch.setattr(executor, "rank", lambda *a, **k: [RouteChoice(p, price, "test", True) for p, price in order])


def verify(s, email="ada@acme.com"):
    return s["client"].post("/v1/run", json={"capability": "contact.verify", "input": {"email": email},
                                             "routing": {"max_cost": "0.02"}}, headers=s["headers"]).json()




def test_a_risky_reading_nobody_resolves_ends_free(signed_up, monkeypatch):
    _icypeas_reads_probable(monkeypatch, [("icypeas", 2000)])
    r = verify(signed_up)
    assert r["status"] == "no_match" and r["billing"]["charged"] == "0"
    assert "probable" in r["attempts"][0]["detail"]
    assert wallet(signed_up)["balance"] == "1"






def test_spent_credit_pool_does_not_hold_a_waterfall_attempt(signed_up, monkeypatch):
    from app import provider_budget
    monkeypatch.setattr(provider_budget, "exhausted", lambda db, p: p == "apollo")
    find = lambda routing=None: signed_up["client"].post("/v1/run", json={
        "capability": "contact.find", "routing": routing or {"provider": "auto"},
        "input": {"first_name": "Alex", "last_name": "nomatch:icypeas nomatch:leadmagic",
                  "company_domain": "example.com"}}, headers=signed_up["headers"])
    r = find().json()
    assert [a["provider"] for a in r["attempts"]] == ["icypeas", "leadmagic", "findymail"]
    assert [a["outcome"] for a in r["attempts"]] == ["no_match", "no_match", "succeeded"]
    assert r["status"] == "succeeded" and r["provider"] == "findymail"
    pinned = find({"provider": "apollo"}).json()
    assert pinned["status"] == "succeeded" and pinned["provider"] == "findymail"
    assert "apollo" not in [a["provider"] for a in pinned["attempts"]]




