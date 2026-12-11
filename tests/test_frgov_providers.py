
import importlib
from types import SimpleNamespace

import pytest

from app.adapters import endpoint as endpoint_mod
from app.adapters import francetravail
from app.adapters.endpoint import EndpointAdapter
from app.catalog import PROVIDERS
from app.catalog.endpoint_manifests import MANIFESTS
from app.config import get_settings
from app.endpoints import RAW_PROVIDERS, raw_status
from app.models import ProviderEndpoint
from app import watch as watch_mod

KEYLESS = ("rechercheentreprises", "bodacc", "decp", "boamp")


def _adapter(provider, endpoint):
    e = {x["endpoint"]: x for x in MANIFESTS[provider]}[endpoint]
    row = ProviderEndpoint(provider=provider, endpoint=endpoint, method=e["method"], title=e["title"],
                           description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
    return EndpointAdapter(row, hold_micro=0)


def _capture(monkeypatch, body, status=200):
    seen = {}

    class R:
        status_code, content, text = status, b"{}", "{}"

        def json(self):
            return body

    def fake_send(method, url, **kw):
        seen.update(method=method, url=url, **kw)
        return R()
    monkeypatch.setattr(endpoint_mod, "send", fake_send)
    return seen


def _settings(monkeypatch, **kw):
    s = get_settings()
    for k, v in kw.items():
        monkeypatch.setattr(s, k, v)
    return s


def test_manifests_are_free_and_keyless_providers_need_no_key():
    assert {e["endpoint"] for e in MANIFESTS["rechercheentreprises"]} == {"/search"}
    assert {e["endpoint"] for e in MANIFESTS["bodacc"]} == {"/records"}
    assert {e["endpoint"] for e in MANIFESTS["decp"]} == {"/data/"}
    assert {e["endpoint"] for e in MANIFESTS["boamp"]} == {"/records"}
    assert {e["endpoint"] for e in MANIFESTS["francetravail"]} == {"/offres/search", "/offres/{id}"}
    for provider in (*KEYLESS, "francetravail"):
        for e in MANIFESTS[provider]:
            assert e["cost"]["model"] == "free" and e["cost"]["estimate_micro"] == 0
            assert "\u2014" not in e["description"]
        assert PROVIDERS[provider]["account"] == "active" and PROVIDERS[provider]["capabilities"] == []
    for provider in KEYLESS:
        _, _, ready = importlib.import_module("app.adapters").LIVE_ADAPTERS[provider]
        assert ready(get_settings())
        assert endpoint_mod._auth(provider) == {}
    assert RAW_PROVIDERS["rechercheentreprises"]["base"] == "https://recherche-entreprises.api.gouv.fr"
    assert RAW_PROVIDERS["decp"]["base"].startswith("https://tabular-api.data.gouv.fr/api/resources/")


def test_company_search_sends_filters_as_query_params(monkeypatch):
    seen = _capture(monkeypatch, {"results": [{"siren": "993861939"}], "total_results": 1})
    adapter = _adapter("rechercheentreprises", "/search")
    resp = adapter.execute(adapter.validate_input(
        {"body": {}, "query": {"activite_principale": "81.21Z", "departement": "59,62", "per_page": 25}, "path": {}}))
    assert seen["method"] == "GET" and seen["url"] == "https://recherche-entreprises.api.gouv.fr/search"
    assert seen["params"] == {"activite_principale": "81.21Z", "departement": "59,62", "per_page": 25}
    assert "Authorization" not in seen["headers"]
    assert adapter.classify(resp).kind == "succeeded"


def test_opendatasoft_and_tabular_urls(monkeypatch):
    seen = _capture(monkeypatch, {"total_count": 1, "results": [{"id": "A1"}]})
    adapter = _adapter("bodacc", "/records")
    adapter.execute(adapter.validate_input({"body": {"where": "registre=\"914175047\"", "limit": 5}, "query": {}, "path": {}}))
    assert seen["url"] == ("https://bodacc-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
                           "annonces-commerciales/records")
    assert seen["params"]["where"] == "registre=\"914175047\""

    adapter = _adapter("boamp", "/records")
    adapter.execute(adapter.validate_input({"body": {}, "query": {"limit": 5}, "path": {}}))
    assert seen["url"] == "https://boamp-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/boamp/records"

    adapter = _adapter("decp", "/data/")
    adapter.execute(adapter.validate_input({"body": {}, "query": {"titulaire_id__exact": "35388884500123"}, "path": {}}))
    assert seen["url"].endswith("/22847056-61df-452d-837d-8b8ceadbfc52/data/")
    assert seen["params"] == {"titulaire_id__exact": "35388884500123"}


def test_france_travail_is_ready_not_live_without_credentials(monkeypatch):
    s = _settings(monkeypatch, france_travail_client_id="", france_travail_client_secret="", enable_live_providers=True)
    _, _, ready = importlib.import_module("app.adapters").LIVE_ADAPTERS["francetravail"]
    assert not ready(s)
    assert raw_status("francetravail") == "ready"
    _settings(monkeypatch, france_travail_client_id="id", france_travail_client_secret="secret")
    assert raw_status("francetravail") == "live"


def test_france_travail_fetches_and_caches_a_token(monkeypatch):
    _settings(monkeypatch, france_travail_client_id="id", france_travail_client_secret="secret")
    francetravail.reset_token()
    calls = []

    def token_send(method, url, **kw):
        calls.append((method, url, kw))
        return SimpleNamespace(status_code=200, json=lambda: {"access_token": "tok", "expires_in": 1499})
    monkeypatch.setattr(francetravail, "send", token_send)
    seen = _capture(monkeypatch, {"resultats": [{"id": "199XKQH"}]}, status=206)
    adapter = _adapter("francetravail", "/offres/search")
    for _ in range(2):
        resp = adapter.execute(adapter.validate_input({"body": {}, "query": {"codeNAF": "81.21Z", "range": "0-49"}, "path": {}}))
    assert len(calls) == 1
    method, url, kw = calls[0]
    assert method == "POST" and url == francetravail.TOKEN_URL and kw["params"] == {"realm": "/partenaire"}
    assert kw["data"]["grant_type"] == "client_credentials" and kw["data"]["scope"] == francetravail.SCOPE
    assert seen["url"] == "https://api.francetravail.io/partenaire/offresdemploi/v2/offres/search"
    assert seen["headers"]["Authorization"] == "Bearer tok"
    assert adapter.classify(resp).kind == "succeeded"
    francetravail.reset_token()


def test_france_travail_token_failure_is_a_provider_error(monkeypatch):
    _settings(monkeypatch, france_travail_client_id="id", france_travail_client_secret="bad")
    francetravail.reset_token()
    monkeypatch.setattr(francetravail, "send",
                        lambda *a, **k: SimpleNamespace(status_code=401, json=lambda: {"error": "invalid_client"}))
    _capture(monkeypatch, {})
    adapter = _adapter("francetravail", "/offres/{id}")
    resp = adapter.execute(adapter.validate_input({"body": {}, "query": {}, "path": {"id": "199XKQH"}}))
    outcome = adapter.classify(resp)
    assert resp.status_code == 502 and outcome.kind == "provider_error" and not outcome.billable
    assert "secret" not in str(resp.payload) and "bad" not in str(resp.payload)


@pytest.mark.parametrize("provider,endpoint,data,field,key", [
    ("rechercheentreprises", "/search", {"results": [{"siren": "993861939", "nom_complet": "CLEANEOBIO"}]}, "siren", "993861939"),
    ("bodacc", "/records", {"results": [{"id": "B202601101301", "url_complete": "https://www.bodacc.fr/x"}]}, "id", "b202601101301"),
    ("decp", "/data/", {"data": [{"__id": 7, "id": "2023_011", "uid": "200040947000182023_011-lot_200_90911200"}]},
     "uid", "200040947000182023_011-lot_200_90911200"),
    ("boamp", "/records", {"results": [{"idweb": "26-107043", "id": "26_107043", "url_avis": "https://www.boamp.fr/x"}]},
     "idweb", "26-107043"),
    ("francetravail", "/offres/search", {"resultats": [{"id": "199XKQH", "intitule": "Agent de proprete"}]}, "id", "199xkqh"),
])
def test_searches_are_watchable_on_a_stable_key(provider, endpoint, data, field, key):
    run = SimpleNamespace(provider=provider, endpoint=endpoint, capability=None, result={"data": data})
    assert len(watch_mod.records(run)) == 1
    key_field, prints, _ = watch_mod._index(run)
    assert key_field == field and list(prints) == [key]


def test_other_watches_keep_their_keys():
    assert watch_mod.record_key({"uid": "u1", "id": "i1"}) == ("id", "i1")
