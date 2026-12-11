"""python -m app.smoke.usajobs  (needs USAJOBS_API_KEY and USAJOBS_USER_AGENT; no spend, the API is free)"""
import json
import sys

from ..adapters.endpoint import EndpointAdapter
from ..catalog.endpoint_manifests import MANIFESTS
from ..config import get_settings
from ..models import ProviderEndpoint

CALLS = [
    ("/codelist/agencysubelements", {"body": {}, "query": {}, "path": {}}),
    ("/search", {"body": {"Keyword": "NAVWAR", "Organization": "NV", "DatePosted": 60, "Fields": "Min",
                          "SortField": "DatePosted", "SortDirection": "Desc", "ResultsPerPage": 3}, "query": {}, "path": {}}),
    ("/historicjoa", {"body": {"HiringAgencyCodes": "NV18", "StartPositionOpenDate": "2026-01-01",
                               "EndPositionOpenDate": "2026-09-30"}, "query": {}, "path": {}}),
]


def main(argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting.")
        return 2
    if not (s.usajobs_api_key and s.usajobs_user_agent):
        print("USAJOBS_API_KEY and USAJOBS_USER_AGENT (the registered email) are both required.")
        return 2
    rows = {e["endpoint"]: e for e in MANIFESTS["usajobs"]}
    failures = 0
    for endpoint, payload in CALLS:
        e = rows[endpoint]
        row = ProviderEndpoint(provider="usajobs", endpoint=endpoint, method=e["method"], title=e["title"],
                               description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
        adapter = EndpointAdapter(row, hold_micro=0)
        print(f"RUN   {e['method']} {endpoint} ...", flush=True)
        payload = adapter.validate_input(payload)
        resp = adapter.execute(payload)
        outcome = adapter.classify(resp)
        print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms")
        if outcome.kind != "succeeded":
            failures += 1
            print(f"      {outcome.detail}")
            continue
        data = resp.payload if isinstance(resp.payload, dict) else {}
        if endpoint == "/search":
            items = ((data.get("SearchResult") or {}).get("SearchResultItems") or [])
            brief = [{k: (it.get("MatchedObjectDescriptor") or {}).get(k) for k in ("PositionTitle", "OrganizationName", "PublicationStartDate", "PositionURI")} for it in items[:3]]
            print(f"      {((data.get('SearchResult') or {}).get('SearchResultCountAll'))} matching; " + json.dumps(brief)[:600])
        elif endpoint == "/historicjoa":
            rows_ = data.get("data") or []
            paging = data.get("paging") or {}
            print(f"      {paging.get('totalCount')} total, page of {len(rows_)}, continuation {'yes' if paging.get('continuationToken') else 'no'}; " + json.dumps(rows_[:2], default=str)[:600])
        else:
            values = ((data.get("CodeList") or [{}])[0].get("ValidValue") or [])
            navy = [v for v in values if str(v.get("Code", "")).startswith("NV")][:5]
            print(f"      {len(values)} codes; Navy sample: " + json.dumps(navy)[:500])
    print("\nAll USAJOBS endpoints answered." if not failures else f"\n{failures} endpoint(s) failed.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
