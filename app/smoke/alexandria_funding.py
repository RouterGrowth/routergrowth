"""python -m app.smoke.alexandria_funding  (needs FIRECRAWL_API_KEY; about 30 to 40 credits, under $0.15)"""
import json
import sys
import time

import httpx

from ..adapters.firecrawl import API_BASE, CREDIT_USD
from ..config import get_settings

TIMEOUT_S = 60
CALLS = [
    ("fireround", "companies/profile", {"id": "vegapay.tech"}),
    ("fireround", "companies/profile", {"id": "bosch.com"}),
    ("fireround", "companies/profile", {"id": "rg-smoke-no-such-company.example"}),
    ("aviato", "companies/funding-rounds", {"website": "vegapay.tech"}),
    ("aviato", "companies/funding-rounds", {"website": "bosch.com"}),
    ("aviato", "companies/funding-rounds", {"website": "rg-smoke-no-such-company.example"}),
]


def _headers() -> dict:
    return {"Authorization": f"Bearer {get_settings().firecrawl_api_key}", "Content-Type": "application/json"}


def _remaining() -> float | None:
    """The team's remaining credits, or None when Firecrawl does not say."""
    try:
        r = httpx.get(f"{API_BASE}/team/credit-usage", headers=_headers(), timeout=TIMEOUT_S)
        data = r.json().get("data") if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    v = data.get("remaining_credits", data.get("remainingCredits"))
    return float(v) if isinstance(v, (int, float)) else None


def _item(got: dict, provider: str) -> dict:
    """Live Alexandria nests the answer at data.alexandria[i] (see adapters/fireround.py)."""
    data = got.get("data")
    if isinstance(data, dict) and isinstance(data.get("alexandria"), list):
        items = [i for i in data["alexandria"] if isinstance(i, dict)]
        return next((i for i in items if i.get("provider") == provider), items[0] if items else {})
    return got


def _rounds(payload) -> list:
    """Round rows wherever the provider put them: a list, or under rounds / funding_rounds / data."""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("rounds", "funding_rounds", "fundingRounds", "data", "results"):
        v = payload.get(key)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            inner = _rounds(v)
            if inner:
                return inner
    return []


def _call(provider: str, capability: str, options: dict) -> dict:
    before = _remaining()
    started = time.monotonic()
    body = {"alexandria": {"provider": provider, "capability": capability, "options": options}}
    try:
        r = httpx.post(f"{API_BASE}/scrape", json=body, headers=_headers(), timeout=TIMEOUT_S)
        status, got = r.status_code, (r.json() if r.content else {})
    except httpx.TimeoutException:
        status, got = 408, {"error": "timed out"}
    except ValueError:
        status, got = r.status_code, {"raw": r.text[:300]}
    took = int((time.monotonic() - started) * 1000)
    time.sleep(2)
    after = _remaining()
    item = _item(got if isinstance(got, dict) else {}, provider)
    payload = item.get("data")
    rounds = _rounds(payload)
    spent = (before - after) if before is not None and after is not None else None
    print(f"RUN   {provider} {capability} {json.dumps(options)}")
    print(f"      HTTP {status} in {took} ms, success {got.get('success') if isinstance(got, dict) else None}, "
          f"creditsCost {item.get('creditsCost', got.get('creditsCost') if isinstance(got, dict) else None)}, "
          f"balance moved {spent if spent is not None else 'unknown'} credits"
          + (f" (${spent * CREDIT_USD:.4f})" if spent is not None else ""))
    print(f"      {len(rounds)} round(s); payload keys {sorted(payload) if isinstance(payload, dict) else type(payload).__name__}")
    if rounds:
        print(f"      first round {json.dumps(rounds[0], default=str)[:500]}")
    elif payload is not None:
        print(f"      payload {json.dumps(payload, default=str)[:500]}")
    if isinstance(payload, dict) and ("totalResults" in payload or "pages" in payload):
        print(f"      totalResults {payload.get('totalResults')}, pages {payload.get('pages')}")
    if not rounds:
        print(f"      raw {json.dumps(got, default=str)[:900]}")
    if isinstance(got, dict) and (got.get("error") or got.get("warning")):
        print(f"      error/warning {str(got.get('error') or got.get('warning'))[:300]}")
    return {"provider": provider, "options": options, "status": status, "rounds": len(rounds),
            "credits_cost": item.get("creditsCost"), "balance_moved": spent}


def main() -> int:
    s = get_settings()
    if not s.firecrawl_api_key:
        print("FIRECRAWL_API_KEY is not set; aborting before any spend.")
        return 2
    start = _remaining()
    print(f"Firecrawl credits remaining at start: {start}")
    results = [_call(*c) for c in CALLS]
    print("Waiting 90 s for Firecrawl's usage counter, which lagged on the first run ...", flush=True)
    time.sleep(90)
    end = _remaining()
    print()
    print("provider   input                                    HTTP  rounds  creditsCost  balance moved")
    for r in results:
        print(f"{r['provider']:<10} {json.dumps(r['options'])[:40]:<40} {r['status']:<5} {r['rounds']:<7} "
              f"{str(r['credits_cost']):<12} {r['balance_moved']}")
    if start is not None and end is not None:
        print(f"Total spent: {start - end} credits (${(start - end) * CREDIT_USD:.4f} at ${CREDIT_USD} a credit)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
