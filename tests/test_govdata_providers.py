
import importlib

from app.adapters import endpoint as endpoint_mod
from app.adapters.endpoint import EndpointAdapter
from app.catalog.endpoint_manifests import MANIFESTS
from app.config import get_settings
from app.endpoints import RAW_PROVIDERS
from app.models import ProviderEndpoint
from app.watch import KEY_FIELDS, RAW_RECORD_PATHS


def _adapter(provider, endpoint):
    e = {x["endpoint"]: x for x in MANIFESTS[provider]}[endpoint]
    row = ProviderEndpoint(provider=provider, endpoint=endpoint, method=e["method"], title=e["title"],
                           description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
    return EndpointAdapter(row, hold_micro=0)


def _capture(monkeypatch, body):
    seen = {}

    class R:
        status_code, content, text = 200, b"{}", "{}"

        def json(self):
            return body

    def fake_send(method, url, **kw):
        seen.update(method=method, url=url, **kw)
        return R()
    monkeypatch.setattr(endpoint_mod, "send", fake_send)
    return seen


def test_manifests_are_free_and_the_providers_need_no_key():
    assert {e["endpoint"] for e in MANIFESTS["grantsgov"]} == {"/search2", "/fetchOpportunity"}
    assert {e["endpoint"] for e in MANIFESTS["federalregister"]} == {
        "/documents.json", "/documents/{document_number}.json", "/agencies/{slug}.json"}
    for provider in ("grantsgov", "federalregister"):
        for e in MANIFESTS[provider]:
            assert e["cost"]["model"] == "free" and e["cost"]["estimate_micro"] == 0
        _, _, ready = importlib.import_module("app.adapters").LIVE_ADAPTERS[provider]
        assert ready(get_settings())
        assert endpoint_mod._auth(provider) == {}
    assert RAW_PROVIDERS["grantsgov"]["base"] == "https://api.grants.gov/v1/api"
    assert RAW_PROVIDERS["federalregister"]["base"] == "https://www.federalregister.gov/api/v1"


def test_grants_search_posts_the_body(monkeypatch):
    seen = _capture(monkeypatch, {"errorcode": 0, "data": {"hitCount": 1, "oppHits": [{"id": "361238", "number": "26-503"}]}})
    adapter = _adapter("grantsgov", "/search2")
    payload = adapter.validate_input({"body": {"keyword": "zero trust", "rows": 5}, "query": {}, "path": {}})
    resp = adapter.execute(payload)
    assert seen["method"] == "POST" and seen["url"] == "https://api.grants.gov/v1/api/search2"
    assert seen["json"] == {"keyword": "zero trust", "rows": 5} and "Authorization" not in seen["headers"]
    assert adapter.classify(resp).kind == "succeeded" and adapter.cost(payload, resp)[0] in (0, None)


def test_federal_register_search_sends_bracketed_filters_as_query_params(monkeypatch):
    seen = _capture(monkeypatch, {"count": 1, "results": [{"document_number": "2026-00206", "type": "Notice"}]})
    adapter = _adapter("federalregister", "/documents.json")
    filters = {"conditions[term]": "zero trust", "conditions[type][]": ["NOTICE"],
               "conditions[agencies][]": ["homeland-security-department", "defense-department"], "per_page": 5}
    resp = adapter.execute(adapter.validate_input({"body": filters, "query": {}, "path": {}}))
    assert seen["method"] == "GET" and seen["url"] == "https://www.federalregister.gov/api/v1/documents.json"
    assert seen["params"]["conditions[term]"] == "zero trust"
    assert seen["params"]["conditions[agencies][]"] == ["homeland-security-department", "defense-department"]
    assert adapter.classify(resp).kind == "succeeded"


def test_federal_register_document_fills_its_path(monkeypatch):
    seen = _capture(monkeypatch, {"document_number": "2026-00206", "comments_close_on": "2026-03-09"})
    adapter = _adapter("federalregister", "/documents/{document_number}.json")
    adapter.execute(adapter.validate_input({"body": {}, "query": {}, "path": {"document_number": "2026-00206"}}))
    assert seen["url"] == "https://www.federalregister.gov/api/v1/documents/2026-00206.json"


def test_both_searches_are_watchable():
    assert RAW_RECORD_PATHS[("grantsgov", "/search2")] == ["data", "oppHits"]
    assert RAW_RECORD_PATHS[("federalregister", "/documents.json")] == ["results"]
    assert "document_number" in KEY_FIELDS and "id" in KEY_FIELDS
    assert KEY_FIELDS.index("url") < KEY_FIELDS.index("document_number")
