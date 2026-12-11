"""python -m app.smoke.fundable  (needs FUNDABLE_API_KEY; about 9 credits, 250 come free with a new key)"""
import json
import sys

from ..adapters.fundable import VERIFIED, FundableAdapter, _resolve
from ..config import get_settings

MISS_DOMAIN = "rg-smoke-no-such-firm.example"


def _call(cap: str, payload: dict, failures: list) -> dict:
    adapter = FundableAdapter(0)
    print(f"RUN   {cap} [{'verified' if cap in VERIFIED else 'NEW'}] {json.dumps(payload)} ...", flush=True)
    resp = adapter.execute(cap, adapter.validate_input(cap, payload), None)
    outcome = adapter.classify(cap, resp)
    meta = resp.payload.get("meta") if isinstance(resp.payload.get("meta"), dict) else {}
    print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms ({outcome.detail or 'no detail'})")
    print(f"      total {meta.get('total_count')}, credits used {meta.get('credits_used')}, left {meta.get('purchased_credits_remaining')} purchased, {meta.get('monthly_credits_remaining')} monthly")
    if outcome.kind == "succeeded":
        out = adapter.normalize(cap, resp)
        print(f"      {json.dumps(out, default=str)[:700]}")
        return out
    if outcome.kind != "no_match":
        failures.append((cap, outcome.kind, outcome.detail))
    return {}


def main() -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting before any spend.")
        return 2
    if not s.fundable_api_key:
        print("FUNDABLE_API_KEY is not set; aborting before any spend.")
        return 2
    failures: list = []

    for kind, field, name in (("industry", "industries", "FinTech"), ("location", "locations", "United States"), ("location", "locations", "New York")):
        row = _resolve(kind, field, name)
        back = _resolve(kind, field, row["permalink"])
        print(f"FREE  {kind} {name!r} -> {json.dumps(row)}; its permalink resolves back: {back['permalink'] == row['permalink']}")

    found = _call("funding.companies", {"days": 30, "stages": ["series_a"], "limit": 1}, failures)
    company = (found.get("companies") or [{}])[0]
    if company.get("id"):
        _call("funding.people", {"company_ids": [company["id"]], "roles": ["founder", "ceo"], "limit": 1}, failures)
    round_id = (company.get("latest_round") or {}).get("id")
    if round_id:
        _call("funding.round_investors", {"round_id": round_id}, failures)
    pre = _call("funding.companies", {"days": 30, "stages": ["seed"], "limit": 1, "sort": "most_recent_raise"}, failures)
    print(f"      a plain seed filter returned stage {((pre.get('companies') or [{}])[0].get('latest_round') or {}).get('stage')}")
    _call("investor.search", {"stages": ["series_a"], "days": 365, "only_lead_deals": True, "sort": "matching_deals", "limit": 1}, failures)
    _call("investor.profile", {"domain": "sequoiacap.com"}, failures)
    _call("investor.people", {"investment_type": "angel", "days": 365, "limit": 1}, failures)
    if company.get("domain"):
        _call("company.funding", {"domain": company["domain"]}, failures)
    for domain in ("questionpro.com", "bosch.com"):
        _call("company.funding", {"domain": domain}, failures)

    print("Sure misses, which should spend nothing:")
    _call("investor.profile", {"domain": MISS_DOMAIN}, failures)
    _call("company.funding", {"domain": MISS_DOMAIN}, failures)
    _call("funding.companies", {"since": "2026-01-01", "until": "2026-01-01", "min_amount_usd": 0, "limit": 1}, failures)
    print()
    for cap, kind, detail in failures:
        print(f"FAILED {cap}: {kind}: {detail[:200]}")
    if failures:
        return 1
    print("Every call answered. Compare the credits above, then update VERIFIED in app/adapters/fundable.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
