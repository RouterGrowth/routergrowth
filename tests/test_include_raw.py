
import copy
import importlib

import pytest



def _run(s, include_raw=None, url="https://www.linkedin.com/in/someone"):
    body = {"capability": "person.enrich", "input": {"profile_url": url}, "routing": {"max_cost": "1"}}
    if include_raw is not None:
        body["response"] = {"include_raw": include_raw}
    r = s["client"].post("/v1/run", headers=s["headers"], json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _keys(v) -> set:
    if isinstance(v, dict):
        return set(v).union(*(_keys(x) for x in v.values()))
    if isinstance(v, list):
        return set().union(*(_keys(x) for x in v))
    return set()


def test_raw_only_when_asked(signed_up):
    assert "raw" not in _run(signed_up)["result"]
    assert "raw" not in _run(signed_up, False, "https://www.linkedin.com/in/other")["result"]
    d = _run(signed_up, True, "https://www.linkedin.com/in/third")
    assert d["status"] == "succeeded" and isinstance(d["result"]["raw"], dict)
    full = signed_up["client"].get(f"/v1/runs/{d['run_id']}", headers=signed_up["headers"]).json()
    assert full["result"]["raw"] == d["result"]["raw"]


def test_raw_endpoint_runs_do_not_store_the_flag():
    from app.api import v1
    body = v1.RunRequest(provider="apify", endpoint="/x/y", input={}, response=v1.ResponseOptions(include_raw=True))
    assert "include_raw" not in v1.routing_opts_of(body)
    body = v1.RunRequest(capability="person.enrich", input={}, response=v1.ResponseOptions(include_raw=True))
    assert v1.routing_opts_of(body)["include_raw"] is True


def test_raw_block_withholds_opted_out_people_and_large_payloads():
    from app import executor
    payload = {"items": [{"name": "A"}]}
    assert executor.raw_block("apify", payload, 0) == {"raw": payload}
    assert set(executor.raw_block("apify", payload, 1)) == {"raw_note"}
    big = {"items": [{"t": "x" * 1000} for _ in range(400)]}
    assert "kB" in executor.raw_block("apify", big, 0)["raw_note"]


def test_mcp_run_passes_include_raw():
    from app import mcp
    run_tool = next(t for t in mcp.TOOLS if t["name"] == "run")
    assert run_tool["inputSchema"]["properties"]["include_raw"]["type"] == "boolean"










def test_raw_keeps_a_providers_own_cost_and_run():
    from app import executor
    row = {"keyword": "crm software", "match": "exact", "impressions": 1830.2, "ctr": 0.042, "average_cpc": 21.7,
           "cost": 1662.4, "clicks": 76.6}
    dfs = {"responses": [{"path": "/v3/keywords_data/google_ads/ad_traffic_by_keywords/live", "http_status": 200,
                          "body": {"status_code": 20000, "cost": 0.075,
                                   "tasks": [{"status_code": 20000, "cost": 0.075, "result": [row]}]}}]}
    body = executor.raw_block("dataforseo", dfs, 0)["raw"]["responses"][0]["body"]
    assert body == {"status_code": 20000, "tasks": [{"status_code": 20000, "result": [row]}]}
    item = {"athlete": "Sam Lee", "run": {"distance_km": 21.1, "time": "1:32:10"}, "cost": {"entry_fee": 45}}
    actor = {"items": [item], "run": {"id": "r1", "status": "SUCCEEDED", "usageTotalUsd": 0.004}}
    assert executor.raw_block("apify", actor, 0) == {"raw": {"items": [item]}}
    assert executor.raw_block("hunter", {"data": {"cost": 1, "run": 2}}, 0) == {"raw": {"data": {"cost": 1, "run": 2}}}


NO_COST_FIELDS = {"agentmail", "bloomberry", "fal", "findymail", "gemini", "googleanalytics", "hnsearch", "hubspot", "hunter", "icypeas",
                  "googleads", "googlemail", "inboxkit", "jira", "linkedinads", "mailivery", "oriane", "outlook", "postiz", "predictleads", "salesforce", "searchconsole",
                  "slack", "supermemory", "teams", "tikhub", "tinyfish", "tomba", "unipile"}


def test_every_provider_behind_a_capability_says_where_its_cost_is():
    from app import executor
    from app.adapters import LIVE_ADAPTERS, wired_capabilities
    serving = {slug for slug in LIVE_ADAPTERS if wired_capabilities(slug)}
    assert serving == set(executor.RAW_COST_FIELDS) | NO_COST_FIELDS
    assert not set(executor.RAW_COST_FIELDS) & NO_COST_FIELDS
