import importlib

import pytest

SPENT = "apollo has used this month's platform credits; it is skipped until the next cycle."


@pytest.fixture()
def apollo_spent(signed_up, monkeypatch):
    from app import provider_budget
    monkeypatch.setattr(provider_budget, "exhausted", lambda db, p: p == "apollo")
    return signed_up


def _run(s, body):
    return s["client"].post("/v1/run", json=body, headers=s["headers"])


PEOPLE = {"capability": "people.search", "input": {"titles": ["Head of Sales"], "company_domains": ["example.com"]},
          "routing": {"prefer": "apollo", "max_cost": "1"}}


def test_a_spent_preferred_provider_is_named_on_the_receipt(apollo_spent):
    r = _run(apollo_spent, PEOPLE).json()
    assert r["status"] == "succeeded" and r["provider"] != "apollo"
    assert "apollo" not in [a["provider"] for a in r["attempts"]]
    assert r["skipped"] == [{"provider": "apollo", "reason": SPENT}]
    assert r["routing_reason"].startswith("apollo was requested first but has used this month's platform credits; ")
    assert "first as requested" not in r["routing_reason"]
    assert any("Not tried on this run: apollo" in h for h in r["hints"])
    again = apollo_spent["client"].get(f"/v1/runs/{r['run_id']}", headers=apollo_spent["headers"]).json()
    assert again["skipped"] == r["skipped"] and again["routing_reason"] == r["routing_reason"]


def test_no_skip_no_field(signed_up):
    r = _run(signed_up, PEOPLE).json()
    assert r["provider"] == "apollo" and r["routing_reason"].startswith("apollo first as requested")
    assert "skipped" not in r and not any("Not tried" in h for h in r.get("hints", []))


def test_a_skip_without_a_preference_keeps_the_reason_and_lists_the_provider(apollo_spent):
    r = _run(apollo_spent, {"capability": "contact.find", "input": {
        "first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"}}).json()
    assert r["status"] == "succeeded" and r["skipped"] == [{"provider": "apollo", "reason": SPENT}]
    assert "apollo" not in r["routing_reason"]


def test_email_enrichment_says_apollo_is_skipped_not_use_apollo(apollo_spent, monkeypatch):
    mock = importlib.import_module("app.adapters.mock")
    from app.adapters.apify import ApifyAdapter
    from app.catalog import wired_providers
    from app.routing import rank
    live = set(wired_providers("person.enrich"))
    monkeypatch.setattr("app.executor.rank", lambda *a, **k: [c for c in rank(*a, **k) if c.provider in live])
    real = mock.MockAdapter.validate_input

    def validate(self, capability, payload):
        if self.provider_slug == "apify":
            return ApifyAdapter(1).validate_input(capability, payload)
        return real(self, capability, payload)

    monkeypatch.setattr(mock.MockAdapter, "validate_input", validate)
    for routing in ({}, {"prefer": "apollo"}, {"provider": "apollo"}):
        r = _run(apollo_spent, {"capability": "person.enrich", "input": {"email": "alex@example.com"},
                                "routing": {**routing, "max_cost": "1"}})
        error = r.json()["error"]
        assert r.status_code == 409 and error["code"] == "provider_not_available", r.text
        assert error["message"].startswith(SPENT + " No other provider can take this input: apify person.enrich reads")
        assert "only apollo enriches from an email" in error["message"] and "provider auto" not in error["message"]
        assert error["details"]["skipped"] == [{"provider": "apollo", "reason": SPENT}]
    ok = _run(apollo_spent, {"capability": "person.enrich", "routing": {"max_cost": "1"},
                             "input": {"profile_url": "https://www.linkedin.com/in/alex-rivera"}}).json()
    assert ok["status"] == "succeeded" and ok["provider"] == "apify" and ok["skipped"][0]["provider"] == "apollo"


def test_email_enrichment_reaches_apollo_when_it_has_credits(signed_up, monkeypatch):
    mock = importlib.import_module("app.adapters.mock")
    from app.adapters.apify import ApifyAdapter
    real = mock.MockAdapter.validate_input
    monkeypatch.setattr(mock.MockAdapter, "validate_input", lambda self, c, p: (
        ApifyAdapter(1).validate_input(c, p) if self.provider_slug == "apify" else real(self, c, p)))
    r = _run(signed_up, {"capability": "person.enrich", "input": {"email": "alex@example.com"},
                         "routing": {"prefer": "apollo", "max_cost": "1"}}).json()
    assert r["status"] == "succeeded" and r["provider"] == "apollo" and "skipped" not in r


def test_inspect_shows_a_spent_provider_as_not_executable(signed_up, monkeypatch):
    from app import provider_budget
    inspect = lambda: signed_up["client"].post(
        "/v1/inspect", json={"capability": "people.search"}, headers=signed_up["headers"]).json()
    before = inspect()
    offer = next(o for o in before["offers"] if o["provider"] == "apollo")
    assert offer["executable"] and "unavailable_reason" not in offer
    assert "apollo" in before["waterfall"]["providers"] and "skipped" not in before["waterfall"]
    monkeypatch.setattr(provider_budget, "exhausted", lambda db, p: p == "apollo")
    after = inspect()
    offer = next(o for o in after["offers"] if o["provider"] == "apollo")
    assert offer["executable"] is False and offer["unavailable_reason"] == SPENT
    assert "apollo" not in after["waterfall"]["providers"]
    assert after["waterfall"]["skipped"] == [{"provider": "apollo", "reason": SPENT}]
    others = [o for o in after["offers"] if o["provider"] != "apollo"]
    assert all("unavailable_reason" not in o for o in others)
    assert [o["executable"] for o in others] == [o["executable"] for o in before["offers"] if o["provider"] != "apollo"]


def test_a_repeated_miss_is_still_replayed_while_a_provider_is_skipped(apollo_spent):
    body = {"capability": "contact.find", "input": {
        "first_name": "Alex", "last_name": "nomatch", "company_domain": "example.com"}}
    first = _run(apollo_spent, body).json()
    assert first["status"] == "no_match" and first["skipped"][0]["provider"] == "apollo"
    second = _run(apollo_spent, body).json()
    assert second["status"] == "no_match" and second.get("repeat_of") == first["run_id"]
