
import importlib

import httpx
import pytest


def _fresh():
    return importlib.import_module("app.adapters.agentmail")


class _Store:
    def __init__(self): self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]


def _wire(monkeypatch, pod_status=200, pod_id="pod_acme"):
    am = _fresh()
    calls = []

    def post(url, json=None, headers=None, timeout=None):
        calls.append((url.removeprefix(am.API_BASE), json))
        if url.endswith("/pods"):
            return httpx.Response(pod_status, json={"pod_id": pod_id, "client_id": json["client_id"]} if pod_status < 400
                                  else {"message": "no pods on this plan"})
        if url.endswith("/domains"):
            return httpx.Response(200, json={"domain_id": json["domain"], "domain": json["domain"], "status": "PENDING",
                                             "records": []})
        address = f"{json['username']}@{json['domain']}"
        return httpx.Response(200, json={"inbox_id": address, "email": address, "display_name": ""})

    def get(url, headers=None, timeout=None, params=None):
        calls.append((url.removeprefix(am.API_BASE), None))
        if url.endswith("/setup-link"):
            return httpx.Response(200, json={"supported": False})
        name = url.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"domain_id": name, "domain": name, "status": "VERIFIED", "records": []})

    monkeypatch.setattr(am.httpx, "post", post)
    monkeypatch.setattr(am.httpx, "get", get)
    monkeypatch.setattr(am, "get_settings", lambda: type("S", (), {"agentmail_api_key": "k"})())
    monkeypatch.setattr(am, "root_spf", lambda domain: None)
    return calls


def _adapter(org="org_ABC123xyz"):
    store = _Store()
    a = _fresh().AgentMailAdapter(0)
    a.context = {"organization_id": org, "resources": store}
    return a, store


def _run(a, capability, payload):
    return a.execute(capability, a.validate_input(capability, payload), None)


def _paths(calls):
    return [c[0] for c in calls]


def test_a_new_domain_and_its_inboxes_live_in_the_workspaces_own_pod(monkeypatch):
    calls = _wire(monkeypatch)
    a, store = _adapter()
    r = _run(a, "email.domain", {"domain": "getacme.com"})
    assert calls[0] == ("/pods", {"name": "rg-pod-org-abc123xyz", "client_id": "rg-pod-org-abc123xyz"})
    assert calls[1][0] == "/pods/pod_acme/domains" and calls[1][1]["domain"] == "getacme.com"
    assert r.payload["_created"] is True and a.classify("email.domain", r).billable
    row = store.get("domain", "getacme.com")
    assert row["meta"]["pod_id"] == "pod_acme" and row["meta"]["charged_through"]

    clock = row["meta"]["charged_through"]
    del calls[:]
    r = _run(a, "email.domain", {"domain": "getacme.com"})
    assert _paths(calls) == ["/domains/getacme.com"]
    row = store.get("domain", "getacme.com")
    assert row["meta"]["pod_id"] == "pod_acme" and row["meta"]["charged_through"] == clock
    assert row["meta"]["status"] == "VERIFIED" and not a.classify("email.domain", r).billable

    del calls[:]
    r = _run(a, "email.inbox", {"name": "alex", "domain": "getacme.com"})
    assert _paths(calls) == ["/pods/pod_acme/inboxes"]
    assert store.get("inbox", "alex@getacme.com")["meta"]["pod_id"] == "pod_acme"
    assert a.classify("email.inbox", r).billable

    del calls[:]
    _run(a, "email.domain", {"domain": "tryacme.com"})
    assert _paths(calls)[0] == "/pods/pod_acme/domains" and "/pods" not in _paths(calls)
    assert store.get("domain", "tryacme.com")["meta"]["pod_id"] == "pod_acme"


def test_two_workspaces_never_share_a_pod():
    am = _fresh()
    assert am.pod_client_id("org_ABC123xyz") == "rg-pod-org-abc123xyz"
    assert am.org_prefix("org_ABC123xyz0") == am.org_prefix("org_ABC123xyz1")
    assert am.pod_client_id("org_ABC123xyz0") != am.pod_client_id("org_ABC123xyz1")
    assert len(am.pod_client_id("org_" + "x" * 90)) <= 64


def test_inboxes_on_a_domain_from_before_pods_stay_at_the_organization_level(monkeypatch):
    calls = _wire(monkeypatch)
    a, store = _adapter()
    store.put("domain", "old.example.com", "dom_old", {"status": "VERIFIED", "charged_through": "2026-12-01T00:00:00+00:00"})
    _run(a, "email.inbox", {"name": "sam", "domain": "old.example.com"})
    assert _paths(calls) == ["/inboxes"]
    assert "pod_id" not in store.get("inbox", "sam@old.example.com")["meta"]
    del calls[:]
    _run(a, "email.domain", {"domain": "new.example.com"})
    assert _paths(calls)[:2] == ["/pods", "/pods/pod_acme/domains"]
    assert store.get("domain", "new.example.com")["meta"]["pod_id"] == "pod_acme"
    assert "pod_id" not in store.get("domain", "old.example.com")["meta"]


@pytest.mark.parametrize("pod_status", [403, 500])
def test_a_pod_that_cannot_be_created_does_not_block_the_domain(monkeypatch, pod_status):
    calls = _wire(monkeypatch, pod_status=pod_status)
    a, store = _adapter()
    r = _run(a, "email.domain", {"domain": "getacme.com"})
    assert _paths(calls)[:2] == ["/pods", "/domains"]
    assert r.payload["_created"] is True and "pod_id" not in store.get("domain", "getacme.com")["meta"]
    store.put("domain", "getacme.com", "getacme.com", {**store.get("domain", "getacme.com")["meta"], "status": "VERIFIED"})
    del calls[:]
    _run(a, "email.inbox", {"name": "alex", "domain": "getacme.com"})
    assert _paths(calls) == ["/inboxes"]


def test_a_pod_call_that_times_out_does_not_block_the_domain(monkeypatch):
    calls = _wire(monkeypatch)
    am = _fresh()
    answer = am.httpx.post

    def post(url, **kwargs):
        if url.endswith("/pods"):
            raise httpx.ConnectTimeout("slow")
        return answer(url, **kwargs)

    monkeypatch.setattr(am.httpx, "post", post)
    a, store = _adapter()
    r = _run(a, "email.domain", {"domain": "getacme.com"})
    assert r.payload["_created"] is True and _paths(calls)[0] == "/domains"
    assert "pod_id" not in store.get("domain", "getacme.com")["meta"]


def test_a_pod_id_cannot_change_the_upstream_path():
    am = _fresh()
    assert am._in_pod("pod_1/../../inboxes") == f"{am.API_BASE}/pods/pod_1%2F..%2F..%2Finboxes"
    assert am._in_pod(None) == am._in_pod("") == am.API_BASE


@pytest.mark.parametrize("org_level_status, verdict", [(200, 0), (404, 1)])
def test_pod_check_reads_a_pod_domain_on_the_organization_level_paths(monkeypatch, org_level_status, verdict):
    am = _fresh()
    ops = importlib.import_module("app.ops.agentmail")
    seen = []

    def post(url, json=None, headers=None, timeout=None):
        seen.append(("POST", url.removeprefix(am.API_BASE)))
        return httpx.Response(200, json={"pod_id": "pod_check"})

    def request(method, url, headers=None, timeout=None, json=None):
        path = url.removeprefix(am.API_BASE)
        seen.append((method, path))
        if path == "/pods/pod_check/domains":
            return httpx.Response(200, json={"domain_id": "dom_9", "pod_id": "pod_check"})
        return httpx.Response(org_level_status if path.startswith("/domains/") else 200, json={})

    settings = type("S", (), {"agentmail_api_key": "k"})()
    monkeypatch.setattr(am.httpx, "post", post)
    monkeypatch.setattr(ops.httpx, "request", request)
    monkeypatch.setattr(am, "get_settings", lambda: settings)
    monkeypatch.setattr(ops, "get_settings", lambda: settings)
    assert ops.pod_check("podcheck.example.com") == verdict
    assert seen == [("POST", "/pods"), ("POST", "/pods"), ("GET", "/pods/pod_check"), ("POST", "/pods/pod_check/domains"),
                    ("GET", "/domains/dom_9"), ("GET", "/domains/dom_9/setup-link"), ("DELETE", "/domains/dom_9"),
                    ("DELETE", "/pods/pod_check")]
    del seen[:]
    assert ops.pod_check() == 0
    assert seen == [("POST", "/pods"), ("POST", "/pods"), ("GET", "/pods/pod_check"), ("DELETE", "/pods/pod_check")]


def test_ops_listing_says_which_pod_a_row_sits_in(signed_up):
    ex = importlib.import_module("app.executor")
    ops = importlib.import_module("app.ops.agentmail")
    db = importlib.import_module("app.db").SessionLocal()
    try:
        store = ex.ResourceStore(db, signed_up["org"], "agentmail")
        store.put("domain", "getacme.com", "dom_1", {"status": "VERIFIED", "pod_id": "pod_acme"})
        store.put("domain", "old.example.com", "dom_0", {"status": "VERIFIED"})
        db.commit()
        pods = {r["name"]: r["pod_id"] for r in ops.listing(db) if r["organization_id"] == signed_up["org"]}
        assert pods == {"getacme.com": "pod_acme", "old.example.com": ""}
    finally:
        db.close()
