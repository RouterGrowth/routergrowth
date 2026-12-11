"""python -m app.smoke.usaspending  (no key, no spend: the API is public)"""
import json
import sys

from ..adapters.endpoint import EndpointAdapter
from ..catalog.endpoint_manifests import MANIFESTS
from ..config import get_settings
from ..models import ProviderEndpoint

CALLS = [
    ("/references/toptier_agencies/", {"body": {"sort": "obligated_amount", "order": "desc"}, "query": {}, "path": {}}),
    ("/agency/{toptier_code}/sub_agency/", {"body": {"fiscal_year": 2026, "limit": 3}, "query": {}, "path": {"toptier_code": "097"}}),
    ("/search/spending_by_award/", {"body": {
        "filters": {"agencies": [{"type": "awarding", "tier": "subtier", "name": "Department of the Navy"}],
                    "time_period": [{"start_date": "2024-10-01", "end_date": "2026-09-30"}],
                    "award_type_codes": ["A", "B", "C", "D"], "naics_codes": ["541512"], "award_amounts": [{"lower_bound": 5_000_000}]},
        "fields": ["Award ID", "Recipient Name", "Award Amount", "End Date"], "limit": 3, "sort": "Award Amount", "order": "desc"},
        "query": {}, "path": {}}),
]


def main(argv: list[str]) -> int:
    if not get_settings().enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting.")
        return 2
    rows = {e["endpoint"]: e for e in MANIFESTS["usaspending"]}
    failures = 0
    for endpoint, payload in CALLS:
        e = rows[endpoint]
        row = ProviderEndpoint(provider="usaspending", endpoint=endpoint, method=e["method"], title=e["title"],
                               description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
        adapter = EndpointAdapter(row, hold_micro=0)
        print(f"RUN   {e['method']} {endpoint} ...", flush=True)
        payload = adapter.validate_input(payload)
        resp = adapter.execute(payload)
        outcome = adapter.classify(resp)
        cost, source = adapter.cost(payload, resp)
        print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms | cost {cost} ({source})")
        if outcome.kind != "succeeded":
            failures += 1
            print(f"      {outcome.detail}")
            continue
        data = resp.payload
        results = data.get("results") if isinstance(data, dict) else None
        print("      " + json.dumps(results[:3] if isinstance(results, list) else data, default=str)[:600])
    print("\nAll USAspending endpoints answered." if not failures else f"\n{failures} endpoint(s) failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
