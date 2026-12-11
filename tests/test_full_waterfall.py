import json
from decimal import Decimal
from types import SimpleNamespace

from app.routing import WATERFALL_ATTEMPTS, attempts, full_waterfall, rank, waterfall_cost_micro


import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")

def _find(signed_up, last_name, routing):
    return signed_up["client"].post("/v1/run", json={
        "capability": "contact.find", "routing": routing,
        "input": {"first_name": "Alex", "last_name": last_name, "company_domain": "example.com"}},
        headers=signed_up["headers"]).json()


def _opts(run_id):
    from app.db import SessionLocal
    from app.models import ApiRun
    with SessionLocal() as db:
        return db.get(ApiRun, run_id).routing_opts


def test_lookups_are_the_free_miss_one_result_capabilities():
    for slug in ("contact.find", "contact.verify", "contact.phone", "person.enrich", "company.enrich"):
        assert full_waterfall(slug) and attempts(slug) is None, slug
    for slug in ("people.search", "seo.serp", "web.search", "company.jobs", "email.send", "linkedin.invite"):
        assert not full_waterfall(slug) and attempts(slug) == WATERFALL_ATTEMPTS, slug




def test_a_miss_on_every_provider_is_still_free(signed_up):
    order = [c.provider for c in rank("contact.find", "best_value", None)]
    r = _find(signed_up, " ".join(f"nomatch:{p}" for p in order), {"provider": "auto", "max_cost": "0.02"})
    assert r["status"] == "no_match" and len(r["attempts"]) == len(order)
    assert r["billing"]["charged"] == "0"


def test_fallback_off_on_a_lookup_is_turned_back_on(signed_up):
    first = rank("contact.find", "best_value", None)[0].provider
    r = _find(signed_up, f"nomatch:{first}", {"provider": "auto", "allow_fallback": False})
    assert r["status"] == "succeeded" and len(r["attempts"]) == 2
    assert _opts(r["run_id"])["allow_fallback"] is True


def test_a_cap_above_the_waterfall_is_kept(signed_up):
    r = _find(signed_up, "Rivera", {"provider": "auto", "max_cost": "0.50"})
    opts = _opts(r["run_id"])
    assert opts["max_cost"] == "0.50" and "max_cost_requested" not in opts




def test_inspect_prices_the_whole_lookup_waterfall(signed_up):
    def inspect(slug):
        return signed_up["client"].post("/v1/inspect", headers=signed_up["headers"],
                                        json={"capability": slug}).json()["waterfall"]
    find = inspect("contact.find")
    assert find["runs_every_provider"] is True
    assert find["providers"] == [c.provider for c in rank("contact.find", "best_value", None)]
    assert Decimal(find["max_cost_for_all"]["amount"]) == Decimal(waterfall_cost_micro("contact.find")) / 1_000_000
    assert "raised" in find["note"]
    assert inspect("people.search")["runs_every_provider"] is False




def _tool(signed_up, arguments):
    r = signed_up["client"].post("/mcp", headers=signed_up["headers"], json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "batch_run", "arguments": arguments}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return result, json.loads(result["content"][0]["text"])


def test_batch_run_max_cost_defaults_to_the_whole_waterfall(signed_up):
    result, body = _tool(signed_up, {
        "capability": "contact.find", "max_total_cost": "0.50", "idempotency_key": "full-wf-default",
        "inputs": [{"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"}],
        "wait_seconds": 10})
    assert not result.get("isError"), body
    full = Decimal(waterfall_cost_micro("contact.find")) / 1_000_000
    assert Decimal(_opts(body["run_ids"][0])["max_cost"]) == full


