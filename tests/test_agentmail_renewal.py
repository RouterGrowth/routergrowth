
import importlib
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.base import RawProviderResponse

pytestmark = pytest.mark.usefixtures("reference_rate")


def _fresh():
    return importlib.import_module("app.adapters.agentmail")


class _Store:
    def __init__(self): self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def delete(self, kind, name): return self.rows.pop((kind, name), None) is not None


class _R:
    def __init__(self, code, body): self.status_code, self._body = code, body
    def json(self): return self._body
    @property
    def text(self): return str(self._body)
    @property
    def content(self): return b"{}"


def _adapter(store):
    a = _fresh().AgentMailAdapter(0)
    a.context = {"organization_id": "org_ABC123xyz", "resources": store}
    return a


def _days_ahead(iso: str) -> float:
    return (datetime.fromisoformat(iso) - datetime.now(timezone.utc)) / timedelta(days=1)


def test_a_new_domain_starts_its_month_and_status_checks_keep_the_clock(monkeypatch):
    am = _fresh()
    store = _Store()
    a = _adapter(store)
    status = {"value": "NOT_STARTED"}
    monkeypatch.setattr(am, "root_spf", lambda domain: [])
    monkeypatch.setattr(am.httpx, "post", lambda url, **kw: _R(200, {"domain_id": "dom_1", "status": status["value"], "records": []}))
    monkeypatch.setattr(am.httpx, "get", lambda url, **kw: _R(200, {} if url.endswith("setup-link") else
                                                               {"domain_id": "dom_1", "status": status["value"], "records": []}))
    payload = a.validate_input("email.domain", {"domain": "snaptech.example"})
    assert a.execute("email.domain", payload, None).payload["_created"] is True
    meta = store.get("domain", "snaptech.example")["meta"]
    assert 29.9 < _days_ahead(meta["charged_through"]) <= 30 and meta["status"] == "NOT_STARTED"

    status["value"] = "VERIFIED"
    store.put("domain", "snaptech.example", "dom_1", {**meta, "charged_through": "2026-11-20T00:00:00+00:00"})
    assert a.execute("email.domain", payload, None).payload["_created"] is False
    meta = store.get("domain", "snaptech.example")["meta"]
    assert meta["charged_through"] == "2026-11-20T00:00:00+00:00" and meta["status"] == "VERIFIED"


def test_a_new_inbox_starts_its_month_and_fetching_it_again_keeps_the_clock(monkeypatch):
    am = _fresh()
    store = _Store()
    store.put("domain", "snaptech.example", "dom_1", {"status": "VERIFIED"})
    a = _adapter(store)
    monkeypatch.setattr(am.httpx, "post", lambda url, **kw: _R(200, {"inbox_id": "sam@snaptech.example", "email": "sam@snaptech.example",
                                                                     "display_name": "Sam"}))
    payload = a.validate_input("email.inbox", {"name": "sam", "domain": "snaptech.example"})
    assert a.execute("email.inbox", payload, None).payload["_existed"] is False
    meta = store.get("inbox", "sam@snaptech.example")["meta"]
    assert 29.9 < _days_ahead(meta["charged_through"]) <= 30 and meta["domain"] == "snaptech.example"

    store.put("inbox", "sam@snaptech.example", "sam@snaptech.example", {**meta, "charged_through": "2026-11-20T00:00:00+00:00"})
    assert a.execute("email.inbox", payload, None).payload["_existed"] is True
    assert store.get("inbox", "sam@snaptech.example")["meta"]["charged_through"] == "2026-11-20T00:00:00+00:00"


def test_delete_hands_back_an_inbox_then_its_domain_for_free(monkeypatch):
    am = _fresh()
    Err = importlib.import_module("app.errors").ApiError
    store = _Store()
    store.put("domain", "snaptech.example", "dom_1", {"status": "VERIFIED"})
    store.put("inbox", "sam@snaptech.example", "sam@snaptech.example", {"domain": "snaptech.example"})
    a = _adapter(store)
    deleted = []
    monkeypatch.setattr(am.httpx, "delete", lambda url, **kw: deleted.append(url) or _R(204, {}))

    with pytest.raises(Err) as e:
        a.validate_input("email.domain", {"domain": "snaptech.example", "delete": True})
    assert "sam@snaptech.example" in e.value.message
    with pytest.raises(Err) as e:
        a.validate_input("email.inbox", {"inbox_id": "someone@else.com", "delete": True})
    assert e.value.code == "forbidden"

    payload = a.validate_input("email.inbox", {"inbox_id": "sam@snaptech.example", "delete": True})
    assert a.quote("email.inbox", payload).price_micro == 0
    resp = a.execute("email.inbox", payload, None)
    o = a.classify("email.inbox", resp)
    assert o.kind == "succeeded" and not o.billable and a.cost("email.inbox", payload, resp) == (0, "estimated")
    assert a.normalize("email.inbox", resp)["deleted"] is True
    assert deleted == [f"{am.API_BASE}/inboxes/sam@snaptech.example"] and store.get("inbox", "sam@snaptech.example") is None

    payload = a.validate_input("email.domain", {"domain": "snaptech.example", "delete": True})
    resp = a.execute("email.domain", payload, None)
    assert not a.classify("email.domain", resp).billable and a.normalize("email.domain", resp)["deleted"] is True
    assert deleted[-1] == f"{am.API_BASE}/domains/dom_1" and store.get("domain", "snaptech.example") is None

    store.put("inbox", "x@snaptech.example", "x@snaptech.example", {"domain": "snaptech.example"})
    monkeypatch.setattr(am.httpx, "delete", lambda url, **kw: _R(500, {}))
    resp = a.execute("email.inbox", a.validate_input("email.inbox", {"inbox_id": "x@snaptech.example", "delete": True}), None)
    assert a.classify("email.inbox", resp).kind == "provider_error" and store.get("inbox", "x@snaptech.example")




