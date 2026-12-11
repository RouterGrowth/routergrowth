
import importlib
import json

import pytest

from app.catalog import CAPABILITIES, effective_status, provider_status

BASE = "https://backend.composio.dev/api/v3.1"


class _Store:
    def __init__(self):
        self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


def _mod():
    return importlib.import_module("app.adapters.hubspot")


def _adapter(org="org_ABC123xyz", accounts=()):
    a = _mod().HubSpotAdapter(0)
    store = _Store()
    for name, ext, meta in accounts:
        store.put("hubspot_account", name, ext, meta)
    a.context = {"organization_id": org, "resources": store}
    return a


OK = {"status": "OK", "user_id": "org_ABC123xyz:hubspot:main", "portal_id": "4455", "hub_domain": "app-eu1.hubspot.com",
      "connected_at": "2026-11-27T10:00:00Z"}


class _R:
    def __init__(self, code, body):
        self.status_code, self._b, self.content, self.text = code, body, b"x", json.dumps(body)
    def json(self): return self._b


def _wire(monkeypatch, handler):
    c = importlib.import_module("app.adapters.composio")
    monkeypatch.setattr(c.get_settings(), "composio_api_key", "ck_test")
    monkeypatch.setattr(c.get_settings(), "composio_base_url", BASE)
    calls = []

    def fake(method, url, **kw):
        assert url.startswith(BASE) and kw["headers"]["x-api-key"] == "ck_test"
        path = url[len(BASE):]
        calls.append((method, path, kw.get("json")))
        return _R(*handler(method, path, kw.get("json")))
    monkeypatch.setattr(c, "send", fake)
    return calls


def test_catalog_and_pricing():
    m = _mod()
    assert provider_status("hubspot") == "live" and effective_status("hubspot.upsert") == "live"
    assert set(m.ENDPOINTS) == {"hubspot.accounts", "hubspot.account", "hubspot.upsert"}
    for cap in m.ENDPOINTS:
        assert m.PRICING[cap]["base"] == 0 and CAPABILITIES[cap]["offers"][0]["price_micro"] == 0
    assert m.label("Client: ACME & Co!") == "client-acme-co" and m.label("") == "main"
    c = importlib.import_module("app.adapters.composio")
    assert c.user_id("org_1", "hubspot", "client-acme") == "org_1:hubspot:client-acme"


def test_contact_fields_map_and_empty_values_are_never_sent():
    m, Err = _mod(), importlib.import_module("app.errors").ApiError
    entry, ignored = m.contact_input({
        "email": " Jane@Acme.com ", "name": "Jane Van Doe", "title": "VP Sales", "job_title": "Chief Revenue Officer",
        "company": "Acme &amp; Co", "domain": "acme.com", "profile_url": "https://www.linkedin.com/in/jane",
        "phone": "", "city": None, "score": 9, "tags": ["a"], "properties": {"hs_lead_status": "NEW", "empty_one": ""}}, 0)
    assert entry["idProperty"] == "email" and entry["id"] == "jane@acme.com"
    assert entry["properties"] == {
        "email": "jane@acme.com", "firstname": "Jane", "lastname": "Van Doe", "jobtitle": "Chief Revenue Officer",
        "company": "Acme & Co", "website": "acme.com", "hs_linkedin_url": "https://www.linkedin.com/in/jane",
        "hs_lead_status": "NEW"}
    assert ignored == ["score", "tags"]
    entry, _ = m.contact_input({"email": "a@b.co", "name": "Al Bo", "first_name": "Albert", "website": "https://b.co",
                                "domain": "b.co", "profile_url": "https://x.com/al"}, 0)
    assert entry["properties"] == {"email": "a@b.co", "firstname": "Albert", "website": "https://b.co"}
    for bad in ("nope", {"name": "No Email"}, {"email": "not-an-email"}, {"email": "a@b.co", "properties": ["x"]},
                {"email": "a@b.co", "properties": {"Bad Name": "x"}}):
        with pytest.raises(Err) as e:
            m.contact_input(bad, 3)
        assert e.value.code == "invalid_request" and "contacts[3]" in e.value.message


def test_upsert_validation_resolves_only_the_workspaces_own_connection():
    Err = importlib.import_module("app.errors").ApiError
    a = _adapter(accounts=[("main", "ca_1", OK)])
    ok = a.validate_input("hubspot.upsert", {"contacts": [{"email": "a@b.co", "company": "B"}, {"email": "A@b.co", "title": "CEO"}]})
    assert ok["account_id"] == "ca_1" and ok["_name"] == "main" and ok["_merged"] == 1
    assert ok["inputs"] == [{"idProperty": "email", "id": "a@b.co", "properties": {"email": "a@b.co", "company": "B", "jobtitle": "CEO"}}]
    assert a.validate_input("hubspot.upsert", {"contacts": [{"email": "a@b.co"}], "account_id": "Main"})["account_id"] == "ca_1"
    for bad, code in (({}, "invalid_request"), ({"contacts": []}, "invalid_request"),
                      ({"contacts": [{"email": "a@b.co"}] * 101}, "invalid_request"),
                      ({"contacts": [{"email": "a@b.co"}], "account_id": "ca_someone_else"}, "forbidden"),
                      ({"contacts": [{"email": "a@b.co"}], "account_id": ["main"]}, "invalid_request")):
        with pytest.raises(Err) as e:
            a.validate_input("hubspot.upsert", bad)
        assert e.value.code == code
    with pytest.raises(Err) as e:
        _adapter().validate_input("hubspot.upsert", {"contacts": [{"email": "a@b.co"}]})
    assert "hubspot.account" in e.value.message
    two = _adapter(accounts=[("main", "ca_1", OK), ("client-acme", "ca_2", OK)])
    with pytest.raises(Err) as e:
        two.validate_input("hubspot.upsert", {"contacts": [{"email": "a@b.co"}]})
    assert "client-acme, main" in e.value.message
    assert two.validate_input("hubspot.upsert", {"contacts": [{"email": "a@b.co"}], "account_id": "client-acme"})["account_id"] == "ca_2"


def test_account_flow_issues_a_link_then_adopts_the_connection(monkeypatch):
    state = {"status": "INITIATED"}

    def handler(method, path, body):
        if (method, path) == ("POST", "/tool_router/session"):
            assert body == {"user_id": "org_ABC123xyz:hubspot:client-acme", "toolkits": {"enable": ["hubspot"]}}
            return 201, {"session_id": "trs_1"}
        if (method, path) == ("POST", "/tool_router/session/trs_1/link"):
            assert body == {"toolkit": "hubspot"}
            return 201, {"redirect_url": "https://connect.composio.dev/link/ln_1", "connected_account_id": "ca_9"}
        if (method, path) == ("GET", "/connected_accounts/ca_9"):
            return 200, {"id": "ca_9", "status": state["status"]}
        if (method, path) == ("POST", "/tools/execute/proxy"):
            assert body == {"connected_account_id": "ca_9", "user_id": "org_ABC123xyz:hubspot:client-acme",
                            "endpoint": "/account-info/v3/details", "method": "GET"}
            return 200, {"status": 200, "data": {"portalId": 4455, "uiDomain": "app-eu1.hubspot.com"}}
        raise AssertionError((method, path))
    calls = _wire(monkeypatch, handler)
    a = _adapter()

    p = a.validate_input("hubspot.account", {"name": "Client ACME"})
    resp = a.execute("hubspot.account", p, None)
    o = a.classify("hubspot.account", resp)
    out = a.normalize("hubspot.account", resp)
    assert o.kind == "succeeded" and not o.billable and o.detail == "connect link issued"
    assert out["name"] == "client-acme" and out["status"] == "PENDING" and not out["connected"]
    assert out["connect_url"] == "https://connect.composio.dev/link/ln_1" and out["account_id"] == "ca_9"
    assert "unverified app" in out["next_step"] and out["count"] == 0
    row = a.context["resources"].get("hubspot_account", "client-acme")
    assert row["external_id"] == "ca_9" and "token" not in json.dumps(row).lower()

    calls.clear()
    out = a.normalize("hubspot.account", a.execute("hubspot.account", p, None))
    assert out["connect_url"] == "https://connect.composio.dev/link/ln_1" and [c[:2] for c in calls] == [("GET", "/connected_accounts/ca_9")]

    state["status"] = "ACTIVE"
    resp = a.execute("hubspot.account", p, None)
    out = a.normalize("hubspot.account", resp)
    assert out["connected"] and out["status"] == "OK" and out["portal_id"] == "4455" and out["connect_url"] == ""
    assert out["hub_domain"] == "app-eu1.hubspot.com" and out["count"] == 1 and "hubspot.upsert" in out["next_step"]
    assert a.classify("hubspot.account", resp).detail == ""
    meta = a.context["resources"].get("hubspot_account", "client-acme")["meta"]
    assert meta["status"] == "OK" and meta["connected_at"] and "connect_url" not in meta

    calls.clear()
    out = a.normalize("hubspot.account", a.execute("hubspot.account", a.validate_input("hubspot.account", {}), None))
    assert out["name"] == "client-acme" and out["connected"] and not any(c[1] == "/tool_router/session" for c in calls)

    resp = a.execute("hubspot.accounts", a.validate_input("hubspot.accounts", {}), None)
    out = a.normalize("hubspot.accounts", resp)
    assert out["count"] == 1 and out["total"] == 1 and out["accounts"][0]["portal_id"] == "4455"
    assert a.classify("hubspot.accounts", resp).kind == "succeeded"


def test_a_dead_link_is_released_and_replaced_and_disconnect_removes_the_row(monkeypatch):
    deleted, answers = [], {"ca_old": (200, {"status": "EXPIRED"}), "delete": (204, {})}

    def handler(method, path, body):
        if method == "GET" and path == "/connected_accounts/ca_old":
            return answers["ca_old"]
        if method == "DELETE":
            deleted.append(path)
            return answers["delete"]
        if (method, path) == ("POST", "/tool_router/session"):
            return 201, {"session_id": "trs_2"}
        if (method, path) == ("POST", "/tool_router/session/trs_2/link"):
            return 201, {"redirect_url": "https://connect.composio.dev/link/ln_2", "connected_account_id": "ca_new"}
        if method == "GET" and path == "/connected_accounts/ca_new":
            return 200, {"status": "ACTIVE"}
        if (method, path) == ("POST", "/tools/execute/proxy"):
            return 200, {"status": 403, "data": {"message": "no scope"}}
        raise AssertionError((method, path))
    _wire(monkeypatch, handler)
    a = _adapter(accounts=[("main", "ca_old", {"status": "PENDING", "connect_url": "https://connect.composio.dev/link/ln_old"})])

    out = a.normalize("hubspot.account", a.execute("hubspot.account", a.validate_input("hubspot.account", {"name": "main"}), None))
    assert deleted == ["/connected_accounts/ca_old"] and out["account_id"] == "ca_new" and out["status"] == "PENDING"
    assert out["connect_url"] == "https://connect.composio.dev/link/ln_2"

    out = a.normalize("hubspot.account", a.execute("hubspot.account", a.validate_input("hubspot.account", {"name": "main"}), None))
    assert out["connected"] and out["portal_id"] == ""

    answers["delete"] = (500, {"error": {"message": "boom", "slug": "Internal"}})
    p = a.validate_input("hubspot.account", {"name": "main", "disconnect": True})
    resp = a.execute("hubspot.account", p, None)
    assert a.classify("hubspot.account", resp).kind == "provider_error" and a.context["resources"].get("hubspot_account", "main")
    answers["delete"] = (404, {})
    resp = a.execute("hubspot.account", p, None)
    out = a.normalize("hubspot.account", resp)
    assert a.classify("hubspot.account", resp).detail == "disconnected" and out["status"] == "DISCONNECTED"
    assert a.context["resources"].get("hubspot_account", "main") is None and out["accounts"] == []


def test_upsert_goes_through_the_proxy_and_reports_created_and_updated(monkeypatch):
    answers = {"proxy": (200, {"status": 200, "data": {"status": "COMPLETE", "results": [
        {"id": "101", "new": True, "properties": {"email": "jane@acme.com"}, "createdAt": "2026-11-27T10:00:00Z", "updatedAt": "2026-11-27T10:00:00Z"},
        {"id": "55", "new": False, "properties": {"email": "bob@acme.com"}, "createdAt": "2025-01-01T00:00:00Z", "updatedAt": "2026-11-27T10:00:00Z"}]}})}
    calls = _wire(monkeypatch, lambda method, path, body: answers["proxy"])
    a = _adapter(accounts=[("main", "ca_1", OK)])

    p = a.validate_input("hubspot.upsert", {"contacts": [
        {"email": "jane@acme.com", "name": "Jane Doe", "title": "VP Sales", "domain": "acme.com", "score": 9},
        {"email": "bob@acme.com", "first_name": "Bob"}]})
    resp = a.execute("hubspot.upsert", p, None)
    assert len(calls) == 1 and calls[0][:2] == ("POST", "/tools/execute/proxy")
    sent = calls[0][2]
    assert sent["connected_account_id"] == "ca_1" and sent["user_id"] == "org_ABC123xyz:hubspot:main"
    assert sent["method"] == "POST" and sent["endpoint"] == "/crm/v3/objects/contacts/batch/upsert"
    assert sent["body"]["inputs"][0] == {"idProperty": "email", "id": "jane@acme.com", "properties": {
        "email": "jane@acme.com", "firstname": "Jane", "lastname": "Doe", "jobtitle": "VP Sales", "website": "acme.com"}}
    o = a.classify("hubspot.upsert", resp)
    assert o.kind == "succeeded" and a.cost("hubspot.upsert", p, resp) == (0, "estimated")
    out = a.normalize("hubspot.upsert", resp)
    assert (out["count"], out["created"], out["updated"]) == (2, 1, 1) and out["account"] == "main" and out["portal_id"] == "4455"
    assert out["contacts"][0] == {"email": "jane@acme.com", "id": "101", "created": True,
                                  "url": "https://app-eu1.hubspot.com/contacts/4455/record/0-1/101"}
    assert out["ignored_fields"] == ["score"] and "score" in out["note"]

    seq = [(200, {"status": 400, "data": {"status": "error", "category": "VALIDATION_ERROR",
                                         "message": 'Property values were not valid: [{"isValid":false,"message":"Property \\"hs_linkedin_url\\" does not exist","error":"PROPERTY_DOESNT_EXIST","name":"hs_linkedin_url"}]'}}),
           answers["proxy"]]
    calls = _wire(monkeypatch, lambda method, path, body: seq.pop(0))
    p = a.validate_input("hubspot.upsert", {"contacts": [{"email": "jane@acme.com", "linkedin_url": "https://www.linkedin.com/in/jane"}]})
    resp = a.execute("hubspot.upsert", p, None)
    assert len(calls) == 2 and "hs_linkedin_url" in calls[0][2]["body"]["inputs"][0]["properties"]
    assert "hs_linkedin_url" not in calls[1][2]["body"]["inputs"][0]["properties"]
    out = a.normalize("hubspot.upsert", resp)
    assert a.classify("hubspot.upsert", resp).kind == "succeeded" and out["dropped_properties"] == ["hs_linkedin_url"]

    bad = (200, {"status": 400, "data": {"message": 'Property values were not valid: [{"message":"Property \\"fav_color\\" does not exist","error":"PROPERTY_DOESNT_EXIST","name":"fav_color"}]'}})
    calls = _wire(monkeypatch, lambda method, path, body: bad)
    p = a.validate_input("hubspot.upsert", {"contacts": [{"email": "jane@acme.com", "properties": {"fav_color": "red"}}]})
    o = a.classify("hubspot.upsert", a.execute("hubspot.upsert", p, None))
    assert len(calls) == 1 and o.kind == "provider_error" and not o.billable and "fav_color" in o.detail and "Nothing was written" in o.detail


def test_upsert_refusals_say_whose_problem_it_is(monkeypatch):
    a = _adapter(accounts=[("main", "ca_1", OK)])
    p = a.validate_input("hubspot.upsert", {"contacts": [{"email": "jane@acme.com"}]})

    def run(answer):
        _wire(monkeypatch, lambda method, path, body: answer)
        return a.classify("hubspot.upsert", a.execute("hubspot.upsert", p, None))

    o = run((200, {"status": 429, "data": {"message": "You have reached your secondly limit."}}))
    assert o.kind == "provider_rate_limited" and not o.billable
    o = run((200, {"status": 403, "data": {"message": "This app hasn't been granted all required scopes", "category": "MISSING_SCOPES"}}))
    assert o.kind == "provider_error" and "write scope" in o.detail
    o = run((429, {"error": {"message": "Too many requests", "slug": "RateLimit"}}))
    assert o.kind == "provider_rate_limited"
    o = run((401, {"error": {"message": "Invalid API key", "slug": "Unauthorized"}}))
    assert o.kind == "provider_error" and "platform key" in o.detail and "Invalid API key" in o.detail
    o = run((200, {"status": 200, "data": {"results": []}}))
    assert o.kind == "provider_error"

    o = run((200, {"status": 401, "data": {"message": "Authentication credentials not found", "category": "INVALID_AUTHENTICATION"}}))
    assert o.kind == "provider_error" and "reconnect" in o.detail
    assert a.context["resources"].get("hubspot_account", "main")["meta"]["status"] == "REVOKED"

    calls = _wire(monkeypatch, lambda method, path, body: (200, {"status": "INACTIVE"}))
    o = a.classify("hubspot.upsert", a.execute("hubspot.upsert", p, None))
    assert [c[:2] for c in calls] == [("GET", "/connected_accounts/ca_1")] and o.kind == "provider_error" and "not active" in o.detail

    fresh = _adapter(accounts=[("main", "ca_1", {"status": "PENDING", "connect_url": "https://connect.composio.dev/link/ln_1"})])
    p2 = fresh.validate_input("hubspot.upsert", {"contacts": [{"email": "jane@acme.com"}]})

    def handler(method, path, body):
        if method == "GET":
            return 200, {"status": "ACTIVE"}
        if body["endpoint"] == "/account-info/v3/details":
            return 200, {"status": 200, "data": {"portalId": 77, "uiDomain": "app.hubspot.com"}}
        return 200, {"status": 200, "data": {"results": [{"id": "9", "new": True, "properties": {"email": "jane@acme.com"}}]}}
    _wire(monkeypatch, handler)
    resp = fresh.execute("hubspot.upsert", p2, None)
    out = fresh.normalize("hubspot.upsert", resp)
    assert fresh.classify("hubspot.upsert", resp).kind == "succeeded" and out["created"] == 1
    assert out["contacts"][0]["url"] == "https://app.hubspot.com/contacts/77/record/0-1/9"


def test_a_timeout_is_reported_as_one(monkeypatch):
    c = importlib.import_module("app.adapters.composio")
    monkeypatch.setattr(c.get_settings(), "composio_api_key", "ck_test")

    def slow(method, url, **kw):
        raise c.httpx.TimeoutException("slow")
    monkeypatch.setattr(c, "send", slow)
    a = _adapter(accounts=[("main", "ca_1", OK)])
    p = a.validate_input("hubspot.upsert", {"contacts": [{"email": "jane@acme.com"}]})
    resp = a.execute("hubspot.upsert", p, None)
    o = a.classify("hubspot.upsert", resp)
    assert resp.status_code == 408 and o.kind == "provider_timeout" and "matches on email" in o.detail


def test_resource_store_remove_drops_the_row(client):
    from app.db import SessionLocal
    from app.executor import ResourceStore
    from app import models
    with SessionLocal() as db:
        org = models.Organization(name="Acme")
        db.add(org)
        db.commit()
        store = ResourceStore(db, org.id, "hubspot")
        store.put("hubspot_account", "main", "ca_1", {"status": "OK"})
        assert [r["name"] for r in store.list("hubspot_account")] == ["main"]
        assert store.remove("hubspot_account", "main") is True and store.list("hubspot_account") == []
        assert store.remove("hubspot_account", "main") is False


def test_a_link_too_old_to_open_is_replaced_not_handed_out_again(monkeypatch):
    minted = []

    def handler(method, path, body):
        if (method, path) == ("POST", "/tool_router/session"):
            return 201, {"session_id": f"trs_{len(minted) + 1}"}
        if method == "POST" and path.endswith("/link"):
            minted.append(path)
            return 201, {"redirect_url": f"https://connect.composio.dev/link/ln_{len(minted)}", "connected_account_id": f"ca_{len(minted)}"}
        if method == "GET" and path.startswith("/connected_accounts/"):
            return 200, {"status": "INITIATED"}
        if method == "DELETE" and path.startswith("/connected_accounts/"):
            return 204, {}
        raise AssertionError((method, path))
    calls = _wire(monkeypatch, handler)
    a = _adapter()
    p = a.validate_input("hubspot.account", {"name": "main"})
    first = a.normalize("hubspot.account", a.execute("hubspot.account", p, None))
    again = a.normalize("hubspot.account", a.execute("hubspot.account", p, None))
    assert first["connect_url"].endswith("ln_1") and again["connect_url"].endswith("ln_1") and len(minted) == 1
    assert "lasts a few minutes" in first["next_step"]

    store = a.context["resources"]
    row = store.get("hubspot_account", "main")
    store.put("hubspot_account", "main", row["external_id"], {**row["meta"], "link_at": "2026-11-27T10:00:00Z"})
    listed = a.normalize("hubspot.accounts", a.execute("hubspot.accounts", {}, None))
    assert listed["accounts"][0]["status"] == "PENDING" and listed["accounts"][0]["connect_url"] == ""
    assert "no longer opens" in listed["next_step"]

    calls.clear()
    resp = a.execute("hubspot.account", p, None)
    fresh = a.normalize("hubspot.account", resp)
    assert a.classify("hubspot.account", resp).detail == "connect link issued"
    assert fresh["connect_url"].endswith("ln_2") and fresh["account_id"] == "ca_2" and len(minted) == 2
    assert ("DELETE", "/connected_accounts/ca_1") in [c[:2] for c in calls]
