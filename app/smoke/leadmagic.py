"""Smoke-test every wired LeadMagic capability with real calls."""

import json
import sys

from ..adapters.leadmagic import CREDIT_USD, VERIFIED, LeadMagicAdapter, paths_for
from ..catalog.seed import micro_to_str
from ..config import get_settings

SMOKE_PAYLOADS: dict[str, dict] = {
    "contact.find": {"first_name": "Satya", "last_name": "Nadella", "company_domain": "microsoft.com"},
    "contact.verify": {"email": "hello@routergrowth.com"},
    "company.enrich": {"domain": "openrouter.ai"},
    "contact.phone": {"profile_url": "https://www.linkedin.com/in/satyanadella/"},
    "company.jobs": {"company": "stripe.com", "limit": 2},
}


def main(argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting before any spend.")
        return 2
    if not s.leadmagic_api_key:
        print("LEADMAGIC_API_KEY is not set; aborting before any spend.")
        return 2

    only = set(argv)
    failures = []
    for cap, payload in SMOKE_PAYLOADS.items():
        if only and cap not in only:
            continue
        tag = "verified" if cap in VERIFIED else "NEW"
        print(f"RUN   {cap} [{tag}] {paths_for(cap)} ...", flush=True)
        adapter = LeadMagicAdapter(0)
        try:
            adapter.validate_input(cap, payload)
            quote = adapter.quote(cap, payload)
            resp = adapter.execute(cap, payload, None)
            outcome = adapter.classify(cap, resp)
            credits = float(resp.payload.get("credits_consumed") or 0) if isinstance(resp.payload, dict) else 0.0
            cost = credits * CREDIT_USD
            margin = f"{quote.price_micro / 1_000_000 / cost:.1f}x" if cost else "n/a"
            line = (f"      -> {outcome.kind} in {resp.duration_ms} ms | credits {credits} "
                    f"(~${cost:.4f} at ${CREDIT_USD}/credit) | our quote ${micro_to_str(quote.price_micro)} ({margin})")
            if outcome.kind == "succeeded":
                print(f"{line}\n      {json.dumps(adapter.normalize(cap, resp), default=str)[:400]}")
            elif outcome.kind == "no_match":
                print(f"{line} ({outcome.detail}) — a miss is a valid outcome; the call path works")
            else:
                print(f"{line} ({outcome.detail})")
                failures.append((cap, outcome.kind, outcome.detail))
        except Exception as e:
            print(f"      -> EXCEPTION {e}")
            failures.append((cap, "exception", str(e)))

    print()
    if failures:
        print("FAILED capabilities (do not promote to VERIFIED):")
        for cap, kind, detail in failures:
            print(f"  {cap}: {kind}: {detail[:160]}")
        return 1
    print("All smoked capabilities passed. Update VERIFIED in app/adapters/leadmagic.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
