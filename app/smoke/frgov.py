"""python -m app.smoke.frgov  (no spend: the French sources are free)"""
import json
import sys

from ..adapters.endpoint import EndpointAdapter
from ..adapters.francetravail import credentialed
from ..catalog.endpoint_manifests import MANIFESTS
from ..config import get_settings
from ..models import ProviderEndpoint

_EMPTY = {"body": {}, "query": {}, "path": {}}
CALLS = [
    ("rechercheentreprises", "/search", {**_EMPTY, "query": {"q": "cleaneobio", "per_page": 0}}),
    ("rechercheentreprises", "/search", {**_EMPTY, "query": {
        "activite_principale": "81.21Z", "departement": "59,62", "tranche_effectif_salarie": "11,12,21",
        "etat_administratif": "A", "minimal": "true", "include": "siege", "per_page": 0}}),
    ("bodacc", "/records", {**_EMPTY, "query": {"where": "registre=\"914175047\"", "order_by": "dateparution desc", "limit": 2}}),
    ("decp", "/data/", {**_EMPTY, "query": {"titulaire_activite_code__exact": "81.21Z", "titulaire_region_code__exact": "32",
                                            "datePublicationDonnees__sort": "desc", "page_size": 2}}),
    ("boamp", "/records", {**_EMPTY, "query": {
        "where": "search(donnees, \"90910000\") and code_departement=\"59\" and nature=\"APPEL_OFFRE\"",
        "select": "idweb,objet,nomacheteur,dateparution,datelimitereponse,url_avis", "order_by": "dateparution desc", "limit": 2}}),
    ("francetravail", "/offres/search", {**_EMPTY, "query": {"codeNAF": "81.21Z", "departement": "59,62", "publieeDepuis": 7,
                                                             "sort": 1, "range": "0-2"}}),
]
ROWS = {"rechercheentreprises": "results", "bodacc": "results", "decp": "data", "boamp": "results", "francetravail": "resultats"}


def main(argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting.")
        return 2
    failures = 0
    for provider, endpoint, payload in CALLS:
        if provider == "francetravail" and not credentialed(s):
            print(f"SKIP  {provider} {endpoint}: FRANCE_TRAVAIL_CLIENT_ID and FRANCE_TRAVAIL_CLIENT_SECRET are not set")
            continue
        e = next(x for x in MANIFESTS[provider] if x["endpoint"] == endpoint)
        row = ProviderEndpoint(provider=provider, endpoint=endpoint, method=e["method"], title=e["title"],
                               description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
        adapter = EndpointAdapter(row, hold_micro=0)
        print(f"RUN   {provider} {e['method']} {endpoint} ...", flush=True)
        payload = adapter.validate_input(payload)
        resp = adapter.execute(payload)
        outcome = adapter.classify(resp)
        cost, source = adapter.cost(payload, resp)
        rows = (resp.payload or {}).get(ROWS[provider]) if isinstance(resp.payload, dict) else None
        print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms | cost {cost} ({source}) | "
              f"{len(rows) if isinstance(rows, list) else 'no'} rows")
        if outcome.kind != "succeeded" or not rows:
            failures += 1
            print(f"      {outcome.detail or 'no rows under ' + ROWS[provider]}")
        print(f"      {json.dumps(resp.payload, default=str, ensure_ascii=False)[:300]}")
    print("\nAll calls passed." if not failures else f"\n{failures} call(s) failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
