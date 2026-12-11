"""python -m app.smoke.govdata  (no key, no spend: both APIs are public)"""
import json
import sys

from ..adapters.endpoint import EndpointAdapter
from ..catalog.endpoint_manifests import MANIFESTS
from ..config import get_settings
from ..models import ProviderEndpoint

_EMPTY = {"body": {}, "query": {}, "path": {}}
CALLS = [
    ("grantsgov", "/search2", {**_EMPTY, "body": {"keyword": "\"zero trust\"", "oppStatuses": "forecasted|posted", "rows": 2}}),
    ("grantsgov", "/fetchOpportunity", {**_EMPTY, "body": {"opportunityId": 361238}}),
    ("federalregister", "/documents.json", {**_EMPTY, "query": {
        "conditions[term]": "zero trust", "conditions[type][]": ["NOTICE"],
        "conditions[agencies][]": ["national-institute-of-standards-and-technology"], "order": "newest", "per_page": 0}}),
    ("federalregister", "/documents/{document_number}.json", {**_EMPTY, "path": {"document_number": "2026-00206"}}),
    ("federalregister", "/agencies/{slug}.json", {**_EMPTY, "path": {"slug": "homeland-security-department"}}),
]


def main(argv: list[str]) -> int:
    if not get_settings().enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting.")
        return 2
    failures = 0
    for provider, endpoint, payload in CALLS:
        e = next(x for x in MANIFESTS[provider] if x["endpoint"] == endpoint)
        row = ProviderEndpoint(provider=provider, endpoint=endpoint, method=e["method"], title=e["title"],
                               description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
        adapter = EndpointAdapter(row, hold_micro=0)
        print(f"RUN   {provider} {e['method']} {endpoint} ...", flush=True)
        payload = adapter.validate_input(payload)
        resp = adapter.execute(payload)
        outcome = adapter.classify(resp)
        cost, source = adapter.cost(payload, resp)
        print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms | cost {cost} ({source})")
        if outcome.kind != "succeeded":
            failures += 1
            print(f"      {outcome.detail}")
        print(f"      {json.dumps(resp.payload, default=str)[:300]}")
    print("\nAll calls passed." if not failures else f"\n{failures} call(s) failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
