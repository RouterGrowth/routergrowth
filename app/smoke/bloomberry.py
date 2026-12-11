"""python -m app.smoke.bloomberry  (needs BLOOMBERRY_API_KEY; 13 credits, 14 if an empty enrichment is billed)"""
import json
import sys

from ..adapters.bloomberry import CREDITS, VERIFIED, BloomberryAdapter
from ..config import get_settings

MISS_DOMAIN = "rg-smoke-no-such-company.example"
CALLS = [
    ("company.technologies", {"domain": "unifygtm.com"}),
    ("technology.changes", {"vendor": "Salesforce CRM", "change": "stopped", "limit": 1}),
    ("technology.customers", {"vendor": "Salesforce CRM", "limit": 1}),
    ("company.technologies", {"domain": MISS_DOMAIN}),
    ("technology.changes", {"domain": MISS_DOMAIN, "limit": 1}),
]


def main() -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting before any spend.")
        return 2
    if not s.bloomberry_api_key:
        print("BLOOMBERRY_API_KEY is not set; aborting before any spend.")
        return 2
    failures, before = [], None
    for cap, payload in CALLS:
        adapter = BloomberryAdapter(0)
        tag = "verified" if cap in VERIFIED else "NEW"
        print(f"RUN   {cap} [{tag}] {json.dumps(payload)} ...", flush=True)
        payload = adapter.validate_input(cap, payload)
        resp = adapter.execute(cap, payload, None)
        outcome = adapter.classify(cap, resp)
        left = adapter.credits_remaining
        spent = float(before) - float(left) if before is not None and left is not None else None
        print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms ({outcome.detail or 'no detail'})")
        print(f"      credits left {left}, this call spent {spent if spent is not None else 'unknown (first read)'}; "
              f"card says {CREDITS[cap]} {'a row' if cap != 'company.technologies' else 'a company'}")
        if outcome.kind == "succeeded":
            print(f"      {json.dumps(adapter.normalize(cap, resp), default=str)[:600]}")
        elif outcome.kind != "no_match":
            failures.append((cap, outcome.kind, outcome.detail))
        before = left if left is not None else before
    print()
    for cap, kind, detail in failures:
        print(f"FAILED {cap}: {kind}: {detail[:200]}")
    if failures:
        return 1
    print("Every call answered. Compare the credits above, then update VERIFIED in app/adapters/bloomberry.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
