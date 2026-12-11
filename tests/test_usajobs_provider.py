
import importlib

from app.adapters import endpoint as endpoint_mod
from app.adapters.endpoint import EndpointAdapter
from app.catalog.endpoint_manifests import MANIFESTS
from app.config import get_settings
from app.endpoints import RAW_PROVIDERS
from app.models import ProviderEndpoint


def test_manifests_declare_the_four_endpoints_as_free():
    rows = {e["endpoint"]: e for e in MANIFESTS["usajobs"]}
    assert set(rows) == {"/search", "/historicjoa", "/codelist/agencysubelements", "/codelist/occupationalseries"}
    for e in rows.values():
        assert e["method"] == "GET" and e["cost"]["model"] == "free" and e["cost"]["estimate_micro"] == 0
        assert "usajobs" in e["tags"]
    assert "Organization" in rows["/search"]["input"]["queryParams"]
    assert RAW_PROVIDERS["usajobs"]["base"] == "https://data.usajobs.gov/api"


def test_provider_is_live_only_with_key_and_registered_email(monkeypatch):
    adapters = importlib.import_module("app.adapters")
    _, _, ready = adapters.LIVE_ADAPTERS["usajobs"]
    s = get_settings()
    monkeypatch.setattr(s, "usajobs_api_key", "k", raising=False)
    monkeypatch.setattr(s, "usajobs_user_agent", "", raising=False)
    assert not ready(s)
    monkeypatch.setattr(s, "usajobs_user_agent", "ops@example.com", raising=False)
    assert ready(s)


def test_search_sends_credential_headers_and_query_params(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "usajobs_api_key", "key-123", raising=False)
    monkeypatch.setattr(s, "usajobs_user_agent", "ops@example.com", raising=False)
    seen = {}

    class R:
        status_code = 200
        content = b"{}"
        text = "{}"

        def json(self):
            return {"SearchResult": {"SearchResultCountAll": 1, "SearchResultItems": [
                {"MatchedObjectId": "123", "MatchedObjectDescriptor": {"PositionTitle": "Program Manager", "OrganizationName": "NAVWAR"}}]}}

    def fake_send(method, url, **kw):
        seen.update(method=method, url=url, **kw)
        return R()

    monkeypatch.setattr(endpoint_mod, "send", fake_send)
    e = {x["endpoint"]: x for x in MANIFESTS["usajobs"]}["/search"]
    row = ProviderEndpoint(provider="usajobs", endpoint="/search", method="GET", title=e["title"], description=e["description"],
                           tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
    adapter = EndpointAdapter(row, hold_micro=0)
    payload = adapter.validate_input({"body": {"Keyword": "PMW 130", "Organization": "NV", "DatePosted": 60}, "query": {}, "path": {}})
    resp = adapter.execute(payload)
    assert seen["method"] == "GET" and seen["url"] == "https://data.usajobs.gov/api/search"
    assert seen["params"]["Keyword"] == "PMW 130" and seen["params"]["Organization"] == "NV"
    assert seen["headers"]["Authorization-Key"] == "key-123" and seen["headers"]["User-Agent"] == "ops@example.com"
    assert adapter.classify(resp).kind == "succeeded"
    assert adapter.cost(payload, resp)[0] in (0, None)
