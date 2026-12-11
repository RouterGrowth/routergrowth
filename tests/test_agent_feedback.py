
import importlib
import json


def _stub_forwarder(monkeypatch) -> list:
    sent = []
    monkeypatch.setattr(importlib.import_module("app.agent_feedback"), "forward", sent.append)
    return sent


def test_feedback_is_accepted_and_forwarded(client, monkeypatch):
    sent = _stub_forwarder(monkeypatch)
    r = client.post("/feedback", json={"type": "missing_capability", "goal": "test", "message": "test"})
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "accepted"
    assert len(sent) == 1
    assert sent[0]["service"] == "routergrowth" and sent[0]["source"] == "http"
    assert sent[0]["feedback"] == {"type": "missing_capability", "goal": "test", "message": "test",
                                   "agent": {"name": "testclient"}}


def test_reports_are_redacted_before_they_leave(client, monkeypatch):
    sent = _stub_forwarder(monkeypatch)
    r = client.post("/feedback", json={"type": "unexpected_response", "goal": "Email the VP Sales of acme.com",
                                       "message": "contact.find returned jane@other.com with Bearer rg_live_0123456789abcdef"})
    assert r.status_code == 202, r.text
    message = sent[0]["feedback"]["message"]
    assert "jane@other.com" not in message and "rg_live_0123456789abcdef" not in message


def test_a_bare_routergrowth_key_is_redacted(client, monkeypatch):
    sent = _stub_forwarder(monkeypatch)
    from app.security import generate_api_key, generate_session_token
    secrets = [generate_api_key("live"), generate_api_key("test"), generate_session_token(),
               "rg_oauth_" + "a1B2-c3D4_e5F6g7H8i9J0k1L2", "rg_refresh_" + "Z9y8X7w6V5u4T3s2R1q0"]
    r = client.post("/feedback", json={"type": "bug", "goal": "run contact.find",
                                       "message": "my key " + ", ".join(secrets) + " fails",
                                       "suggestion": f"accept curl -H 'x-key: {secrets[1]}'",
                                       "evidence": {"request": {"query": f"key={secrets[0]}&limit=5"}}})
    assert r.status_code == 202, r.text
    report = json.dumps(sent[0])
    assert not [s for s in secrets if s in report] and not [s for s in secrets if s[:12] in report]
    assert "my key" in report and "fails" in report


def test_agents_find_the_endpoint(client, monkeypatch):
    _stub_forwarder(monkeypatch)
    doc = client.get("/.well-known/agent-feedback").json()
    assert doc["endpoint"].endswith("/feedback") and "missing_capability" in doc["types"]
    for r in (client.get("/v1/runs"), client.post("/v1/feedback", json={})):
        assert r.status_code in (401, 404) and r.headers["link"] == '</feedback>; rel="agent-feedback"'
    assert "link" not in client.get("/healthz").headers
    assert client.post("/feedback", json={"type": "bug", "goal": "g", "message": "m"},
                       headers={"Host": "api.routergrowth.com"}).status_code == 202


def test_mcp_tool_forwards_with_the_workspace(signed_up, monkeypatch):
    sent = _stub_forwarder(monkeypatch)
    c, h = signed_up["client"], signed_up["headers"]

    def call(arguments):
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "feedback", "arguments": arguments}})
        assert r.status_code == 200, r.text
        result = r.json()["result"]
        return result, json.loads(result["content"][0]["text"])

    result, ack = call({"type": "missing_capability", "goal": "Collect G2 reviews of a competitor",
                        "message": "No capability returns G2 reviews", "endpoint": "reviews.g2"})
    assert "isError" not in result and ack["status"] == "accepted"
    assert sent[0]["source"] == "mcp" and sent[0]["account"] == signed_up["org"]

    result, bad = call({"kind": "bug", "summary": "the old shape"})
    assert result["isError"] is True and bad["error"]["code"] == "invalid_feedback"
    assert len(sent) == 1




