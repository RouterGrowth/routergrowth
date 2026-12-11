
import json

import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")


def rpc(client, method, params=None, id_=1, headers=None):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return client.post("/mcp", json=msg, headers=headers or {})


def tool(client, name, arguments=None, headers=None):
    r = rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def payload_of(result):
    return json.loads(result["content"][0]["text"])


def test_initialize_and_tools_list(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    r = rpc(client, "initialize", {"protocolVersion": "2025-06-18",
                                   "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
            headers=headers)
    assert r.status_code == 200
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-06-18"
    assert res["serverInfo"]["name"] == "routergrowth"
    assert "inspect" in res["instructions"]

    for version in ("2025-11-25", "2025-03-26", "2024-11-05"):
        res2 = rpc(client, "initialize", {"protocolVersion": version}, headers=headers).json()["result"]
        assert res2["protocolVersion"] == version
    for version in ("1999-01-01", "2026-07-28"):
        res2 = rpc(client, "initialize", {"protocolVersion": version}, headers=headers).json()["result"]
        assert res2["protocolVersion"] == "2025-11-25"
    assert rpc(client, "server/discover", headers=headers).json()["error"]["code"] == -32601

    tools = rpc(client, "tools/list", headers=headers).json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["discover", "inspect", "run", "batch_run", "runs", "get_run", "watch", "watches", "events", "history", "feedback",
                                          "tables", "table_write", "skills", "skill_write",
                                          "balance"]
    assert all("inputSchema" in t for t in tools)


def test_notification_returns_202_and_get_is_405(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                    headers=headers)
    assert r.status_code == 202
    for probe in (client.get("/mcp"), client.get("/mcp", headers=headers), client.delete("/mcp", headers=headers)):
        assert probe.status_code == 405 and probe.headers["allow"] == "POST"
    assert rpc(client, "no/such/method", headers=headers).json()["error"]["code"] == -32601
    r = client.post("/mcp", content=b"not json",
                    headers={"Content-Type": "application/json", **headers})
    assert r.status_code == 400 and r.json()["error"]["code"] == -32700




EMPTY_LIST_METHODS = ("resources/list", "resources/templates/list", "prompts/list")


def test_a_reconnect_is_only_a_handshake_and_nothing_depends_on_it(signed_up):
    from app.mcp import EMPTY_LISTS

    assert tuple(EMPTY_LISTS) == EMPTY_LIST_METHODS
    client, headers = signed_up["client"], signed_up["headers"]
    assert payload_of(tool(client, "balance", headers=headers))["currency"] == "USD"

    hello = {"protocolVersion": "2025-11-25", "capabilities": {"roots": {"listChanged": True}, "elicitation": {}},
             "clientInfo": {"name": "claude-code", "title": "Claude Code", "version": "2.1.0"}}
    listings = []
    for _ in range(4):
        assert rpc(client, "server/discover", headers=headers).json()["error"]["code"] == -32601
        r = rpc(client, "initialize", hello, id_=0, headers=headers)
        assert r.status_code == 200 and "mcp-session-id" not in r.headers
        assert r.json()["id"] == 0 and r.json()["result"]["protocolVersion"] == "2025-11-25"
        r = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
        assert r.status_code == 202
        listings.append(rpc(client, "tools/list", headers=headers).json()["result"]["tools"])
    assert listings[0] and all(tools == listings[0] for tools in listings)
    assert payload_of(tool(client, "balance", headers=headers))["currency"] == "USD"


def test_unauthenticated_request_challenges_for_oauth(client):
    for msg in ({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                 "params": {"name": "discover", "arguments": {"query": "email"}}}):
        r = client.post("/mcp", json=msg)
        assert r.status_code == 401, msg["method"]
        challenge = r.headers["WWW-Authenticate"]
        assert challenge.startswith("Bearer ")
        assert "/.well-known/oauth-protected-resource" in challenge
        assert 'scope="mcp"' in challenge and "error=" not in challenge

    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    headers={"Authorization": "Bearer rg_oauth_nope"})
    assert r.status_code == 401
    assert 'error="invalid_token"' in r.headers["WWW-Authenticate"]


def test_discover_works_with_any_valid_key(signed_up):
    result = tool(signed_up["client"], "discover", {"query": "find a verified email"},
                  headers=signed_up["headers"])
    assert result.get("isError") is not True
    assert any(i["capability"] == "contact.find" for i in payload_of(result)["items"])




def test_tool_errors_are_results_not_http_errors(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    result = tool(client, "inspect", {"capability": "does.not.exist"}, headers=headers)
    assert result["isError"] is True
    assert payload_of(result)["error"]["code"] == "capability_not_found"

    result = tool(client, "run", {"capability": "contact.find"}, headers=headers)
    assert result["isError"] is True
    assert payload_of(result)["error"]["code"] == "invalid_request"

    result = tool(client, "nope", headers=headers)
    assert result["isError"] is True


def test_batch_run_executes_concurrently_with_item_receipts(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    result = payload_of(tool(client, "batch_run", {
        "capability": "contact.find",
        "inputs": [
            {"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"},
            {"first_name": "Sam", "last_name": "Chen", "company_domain": "example.org"},
        ],
        "max_cost": "0.10", "max_total_cost": "0.20",
        "idempotency_key": "mcp-batch-1", "wait_seconds": 10,
    }, headers=headers))
    assert result["done"] is True
    assert result["count"] == 2
    assert result["counts"] == {"succeeded": 2}
    assert len(result["run_ids"]) == len(set(result["run_ids"])) == 2
    assert all(item["attempts"] and item["billing"]["charged"] for item in result["items"])

    replay = payload_of(tool(client, "batch_run", {
        "capability": "contact.find",
        "inputs": [
            {"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"},
            {"first_name": "Sam", "last_name": "Chen", "company_domain": "example.org"},
        ],
        "max_cost": "0.10", "max_total_cost": "0.20",
        "idempotency_key": "mcp-batch-1", "wait_seconds": 10,
    }, headers=headers))
    assert replay["run_ids"] == result["run_ids"]


def test_batch_run_enforces_total_cost_cap(signed_up):
    result = tool(signed_up["client"], "batch_run", {
        "capability": "contact.find",
        "inputs": [{"first_name": "A", "last_name": "B", "company_domain": "example.com"}] * 3,
        "max_cost": "0.10", "max_total_cost": "0.20", "idempotency_key": "too-small",
    }, headers=signed_up["headers"])
    assert result["isError"] is True
    assert payload_of(result)["error"]["code"] == "cost_limit_exceeded"






def test_oauth_access_token_authenticates_mcp(signed_up, oauth_token):
    client = signed_up["client"]
    headers = {"Authorization": f"Bearer {oauth_token['access_token']}"}
    assert rpc(client, "tools/list", headers=headers).status_code == 200
    wallet = payload_of(tool(client, "balance", headers=headers))
    assert wallet["currency"] == "USD"


def test_keyed_url_serves_mcp_without_headers(signed_up):
    client = signed_up["client"]
    key = signed_up["headers"]["Authorization"].removeprefix("Bearer ")
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    plain = client.post("/mcp", json=msg, headers=signed_up["headers"]).json()
    keyed = client.post(f"/mcp/k/{key}", json=msg).json()
    assert keyed == plain

    for bad in ("rg_sess_abc", "rg_oauth_abc", "not-a-key"):
        r = client.post(f"/mcp/k/{bad}", json=msg)
        assert r.status_code == 401 and "WWW-Authenticate" not in r.headers
    r = client.post("/mcp/k/rg_live_unknown", json=msg)
    assert r.status_code == 401 and "WWW-Authenticate" not in r.headers
    assert client.get(f"/mcp/k/{key}").status_code == 405


def test_a_waiting_tool_call_does_not_stall_other_requests(signed_up, monkeypatch):
    import importlib
    import threading
    import time

    client, headers = signed_up["client"], signed_up["headers"]
    release = threading.Event()
    monkeypatch.setattr(importlib.import_module("app.api.v1"), "get_wallet",
                        lambda **_: release.wait(5) and {"balance": "0.00"})
    call = threading.Thread(target=tool, args=(client, "balance"), kwargs={"headers": headers})
    call.start()
    time.sleep(0.2)
    started = time.monotonic()
    assert client.get("/healthz").status_code == 200
    elapsed = time.monotonic() - started
    release.set()
    call.join()
    assert elapsed < 2, f"/healthz waited {elapsed:.1f}s behind an MCP tool call"


def test_batch_receipt_reports_replayed_items_apart(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    people = [{"first_name": n, "last_name": "Rivera", "company_domain": "example.com"} for n in ("Alex", "Sam", "Kim")]
    args = {"capability": "contact.find", "max_cost": "0.10", "max_total_cost": "0.50",
            "idempotency_key": "replay-batch", "wait_seconds": 10}
    first = payload_of(tool(client, "batch_run", {**args, "inputs": people[:2]}, headers=headers))
    assert "replayed" not in first["billing"] and not any(i.get("replayed") for i in first["items"])
    second = payload_of(tool(client, "batch_run", {**args, "inputs": people}, headers=headers))
    assert second["run_ids"][:2] == first["run_ids"]
    assert [bool(i.get("replayed")) for i in second["items"]] == [True, True, False]
    assert second["billing"]["charged"] == second["items"][2]["billing"]["charged"]
    assert second["billing"]["replayed"]["count"] == 2
    assert second["billing"]["replayed"]["charged"] == first["billing"]["charged"]



MODERN = "2026-07-28"


def modern(client, method, params=None, id_=1, headers=None, version=MODERN, name=None, drop=(), meta=None):
    envelope = {"io.modelcontextprotocol/protocolVersion": version,
                "io.modelcontextprotocol/clientInfo": {"name": "modern-test", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {}} if meta is None else meta
    body = {"jsonrpc": "2.0", "id": id_, "method": method, "params": {**(params or {}), "_meta": envelope}}
    mirrored = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if method == "tools/call":
        mirrored["Mcp-Name"] = name or (params or {}).get("name", "")
    return client.post("/mcp", json=body,
                       headers={**(headers or {}), **{k: v for k, v in mirrored.items() if k not in drop}})


def serve_modern_to(monkeypatch, workspaces):
    from app.config import get_settings
    monkeypatch.setenv("MCP_MODERN_WORKSPACES", workspaces)
    get_settings.cache_clear()


@pytest.fixture()
def modern_on(signed_up, monkeypatch):
    serve_modern_to(monkeypatch, f"org_someone_else, {signed_up['org']}")
    return signed_up


def test_modern_protocol_is_off_until_the_workspace_is_listed(signed_up, monkeypatch):
    client, headers = signed_up["client"], signed_up["headers"]
    for listed in ("", "org_someone_else"):
        serve_modern_to(monkeypatch, listed)
        r = modern(client, "server/discover", headers=headers)
        assert r.status_code == 200 and r.json()["error"]["code"] == -32601
        assert "initialize" in r.json()["error"]["message"]
        listing = modern(client, "tools/list", headers=headers).json()["result"]
        assert set(listing) == {"tools"}
    serve_modern_to(monkeypatch, "all")
    assert "supportedVersions" in modern(client, "server/discover", headers=headers).json()["result"]


def test_modern_discover_list_and_call_without_a_handshake(modern_on):
    client, headers = modern_on["client"], modern_on["headers"]
    r = modern(client, "server/discover", id_="discover-1", headers=headers)
    assert r.status_code == 200 and "mcp-session-id" not in r.headers
    found = r.json()["result"]
    assert r.json()["id"] == "discover-1"
    assert found["supportedVersions"] == ["2026-07-28"]
    assert found["capabilities"] == {"tools": {"listChanged": False}}
    assert "inspect" in found["instructions"]
    assert (found["resultType"], found["ttlMs"], found["cacheScope"]) == ("complete", 0, "private")
    assert found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "routergrowth"
    old = rpc(client, "initialize", {"protocolVersion": "2025-11-25"}, headers=headers).json()["result"]
    assert (found["instructions"], found["capabilities"]) == (old["instructions"], old["capabilities"])
    assert found["_meta"]["io.modelcontextprotocol/serverInfo"] == old["serverInfo"]

    r = modern(client, "tools/list", headers=headers)
    assert r.status_code == 200
    listing = r.json()["result"]
    assert listing["tools"] == rpc(client, "tools/list", headers=headers).json()["result"]["tools"]
    assert (listing["resultType"], listing["ttlMs"], listing["cacheScope"]) == ("complete", 0, "private")

    r = modern(client, "tools/call", {"name": "balance", "arguments": {}}, headers=headers)
    assert r.status_code == 200
    called = r.json()["result"]
    assert called["resultType"] == "complete" and "ttlMs" not in called and "isError" not in called
    assert payload_of(called)["currency"] == "USD" and called["structuredContent"]["currency"] == "USD"
    r = modern(client, "tools/call", {"name": "get_run", "arguments": {"run_id": "run_nope"}}, headers=headers)
    assert r.status_code == 200 and r.json()["result"]["isError"] is True
    assert r.json()["result"]["resultType"] == "complete"
    r = modern(client, "tools/call", {"name": "balancé", "arguments": {}}, headers=headers,
               name="=?base64?YmFsYW5jw6k=?=")
    assert r.status_code == 200 and r.json()["result"]["isError"] is True

    for method, key in (("resources/list", "resources"), ("resources/templates/list", "resourceTemplates"),
                        ("prompts/list", "prompts")):
        empty = modern(client, method, headers=headers).json()["result"]
        assert empty[key] == [] and empty["resultType"] == "complete" and empty["cacheScope"] == "private"


def test_modern_requests_that_do_not_hold_together_are_told_why(modern_on):
    client, headers = modern_on["client"], modern_on["headers"]

    def refused(r, status, code):
        assert r.status_code == status, r.text
        assert r.json()["error"]["code"] == code, r.text
        return r.json()["error"]

    refused(modern(client, "tools/list", headers=headers, meta={}), 400, -32602)
    missing = refused(modern(client, "tools/list", headers=headers,
                             meta={"io.modelcontextprotocol/protocolVersion": MODERN}), 400, -32602)
    assert "clientCapabilities" in missing["message"]
    bare = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "server/discover"}, headers=headers)
    refused(bare, 400, -32602)
    refused(modern(client, "tools/list", headers=headers, drop=("MCP-Protocol-Version",)), 400, -32020)
    refused(modern(client, "tools/list", headers=headers, drop=("Mcp-Method",)), 400, -32020)
    refused(modern(client, "tools/list", headers={**headers, "Mcp-Method": "tools/call"}, drop=("Mcp-Method",)),
            400, -32020)
    refused(modern(client, "tools/call", {"name": "balance", "arguments": {}}, headers=headers, name="run"),
            400, -32020)
    refused(modern(client, "tools/call", {"name": "balance", "arguments": {}}, headers=headers, drop=("Mcp-Name",)),
            400, -32020)
    refused(client.post("/mcp", headers={**headers, "MCP-Protocol-Version": "2025-11-25", "Mcp-Method": "tools/list"},
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {"_meta": {
                            "io.modelcontextprotocol/protocolVersion": MODERN,
                            "io.modelcontextprotocol/clientCapabilities": {}}}}), 400, -32020)
    assert refused(modern(client, "tools/call", {"name": "run", "arguments": {"capability": "seo.serp", "input": {}}},
                          headers=headers, name="balance"), 400, -32020)
    assert payload_of(tool(client, "runs", headers=headers))["items"] == []
    unsupported = refused(modern(client, "tools/list", headers=headers, version="2027-01-01"), 400, -32022)
    assert unsupported["data"]["requested"] == "2027-01-01"
    assert unsupported["data"]["supported"][0] == MODERN and "2025-11-25" in unsupported["data"]["supported"]
    unknown = refused(modern(client, "resources/read", {"uri": "file:///x"}, headers=headers), 404, -32601)
    assert unknown["data"]["methods"] == ["server/discover", "tools/list", "tools/call"]
    note = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}}
    assert client.post("/mcp", json=note, headers={**headers, "MCP-Protocol-Version": MODERN}).status_code == 202
    refused(client.post("/mcp", json=note, headers={**headers, "MCP-Protocol-Version": "2027-01-01"}), 400, -32022)
    r = modern(client, "server/discover")
    assert r.status_code == 401 and "WWW-Authenticate" in r.headers


def test_handshake_clients_are_served_exactly_as_before_next_to_modern_ones(modern_on, monkeypatch):
    client, headers = modern_on["client"], modern_on["headers"]
    negotiated = {**headers, "MCP-Protocol-Version": "2025-11-25"}

    def answers():
        hello = {"protocolVersion": "2026-07-28", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}
        calls = [rpc(client, "initialize", hello, headers=headers),
                 rpc(client, "initialize", hello, headers={**headers, "MCP-Protocol-Version": MODERN}),
                 client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=negotiated),
                 rpc(client, "ping", headers=negotiated),
                 rpc(client, "tools/list", headers=negotiated),
                 rpc(client, "tools/list", headers=headers),
                 rpc(client, "tools/call", {"name": "balance", "arguments": {}, "_meta": {"progressToken": 7}},
                     headers=negotiated),
                 rpc(client, "resources/list", headers=negotiated),
                 rpc(client, "no/such/method", headers=negotiated)]
        return [(r.status_code, r.content) for r in calls]

    with_modern = answers()
    serve_modern_to(monkeypatch, "")
    assert with_modern == answers()
    assert [status for status, _ in with_modern] == [200, 200, 202, 200, 200, 200, 200, 200, 200]
    assert json.loads(with_modern[0][1])["result"]["protocolVersion"] == "2025-11-25"
    assert b"resultType" not in b"".join(body for _, body in with_modern)


def test_modern_protocol_on_the_keyed_url_and_the_directory_surfaces(modern_on):
    client, headers = modern_on["client"], modern_on["headers"]
    key = headers["Authorization"].removeprefix("Bearer ")
    envelope = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    mirrored = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "server/discover"}
    body = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": envelope}}
    keyed = client.post(f"/mcp/k/{key}", json=body, headers=mirrored).json()["result"]
    assert keyed == modern(client, "server/discover", headers=headers, meta=envelope).json()["result"]
    for path in ("/mcp/directory", "/mcp/claude"):
        r = client.post(path, json=body, headers={**headers, **mirrored})
        assert r.status_code == 200 and r.json()["result"]["supportedVersions"] == [MODERN]
        old = client.post(path, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                          headers=headers).json()["result"]
        assert r.json()["result"]["instructions"] == old["instructions"]


def test_a_modern_connect_counts_like_a_handshake_in_the_first_run_record(modern_on):
    from app import first_run
    from app.db import SessionLocal
    from app.models import Organization

    client, headers = modern_on["client"], modern_on["headers"]
    modern(client, "server/discover", headers=headers)
    modern(client, "tools/list", headers=headers)
    with SessionLocal() as db:
        calls = db.get(Organization, modern_on["org"]).agent_calls
    assert calls["client"] == "modern-test" and calls["tools"] == {"server/discover": 1, "tools/list": 1}
    assert first_run.connect_detail(calls) == "authorized"




def test_modern_header_checks_on_their_own(client):
    from app.mcp import _header_value, _is_modern, _modern_rejection

    envelope = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "balance", "_meta": envelope}}
    sent = {"mcp-protocol-version": MODERN, "mcp-method": "tools/call", "mcp-name": "balance"}
    assert _modern_rejection(call, sent) is None
    assert _modern_rejection(call, {**sent, "repeated": ["mcp-name"]})[0] == -32020
    assert _header_value("=?base64?YmFsYW5jw6k=?=") == "balancé" and _header_value("balance") == "balance"
    assert _header_value("=?base64?@@@?=") == "=?base64?@@@?=" and _header_value("=?base64?/w==?=") is None
    assert _modern_rejection(call, {**sent, "mcp-name": "=?base64?/w==?="})[0] == -32020
    assert not _is_modern({"method": "initialize", "params": {"_meta": envelope}}, {"mcp-protocol-version": MODERN})
    assert not _is_modern({"method": "tools/list"}, {"mcp-protocol-version": "2025-11-25"})
    assert not _is_modern({"method": "tools/call", "params": {"_meta": {"progressToken": 1}}}, {})
    assert _is_modern({"method": "tools/list"}, {"mcp-protocol-version": MODERN})
    assert _is_modern(call, {}) and _is_modern({"method": "server/discover"}, {})
