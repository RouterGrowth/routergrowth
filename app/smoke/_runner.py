"""Shared smoke runner for simple (endpoint-table) providers.

A provider smoke module declares its adapter module and payloads and calls
`run(...)`. One real call per capability: validate → quote → execute →
classify → normalize, printing the ledger cost next to our quote."""

import json
import sys

from ..catalog.seed import micro_to_str
from ..config import get_settings


def run(slug: str, adapter_cls, payloads: dict[str, dict], credentialed: bool, verified: set[str],
        argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting before any spend.")
        return 2
    if not credentialed:
        print(f"{slug} credentials are not set; aborting before any spend.")
        return 2
    only = set(argv)
    failures = []
    for key, payload in payloads.items():
        cap = key.split(":")[0]
        if only and key not in only and cap not in only:
            continue
        tag = "verified" if cap in verified else "NEW"
        print(f"RUN   {key} [{tag}] ...", flush=True)
        adapter = adapter_cls(0)
        try:
            payload = adapter.validate_input(cap, payload)
            quote = adapter.quote(cap, payload)
            resp = adapter.execute(cap, payload, None)
            outcome = adapter.classify(cap, resp)
            cost, source = adapter.cost(cap, payload, resp) if hasattr(adapter, "cost") else (None, None)
            cost_usd = (cost or 0) / 1_000_000
            margin = f"{quote.price_micro / 1_000_000 / cost_usd:.1f}x" if cost_usd else "n/a"
            line = (f"      -> {outcome.kind} in {resp.duration_ms} ms | provider cost ${cost_usd:.4f} ({source})"
                    f" | our quote ${micro_to_str(quote.price_micro)} ({margin})")
            if outcome.kind == "succeeded":
                print(f"{line}\n      {json.dumps(adapter.normalize(cap, resp), default=str)[:400]}")
            elif outcome.kind == "no_match":
                print(f"{line} ({outcome.detail}) — a miss is a valid outcome; the call path works")
            else:
                print(f"{line} ({outcome.detail})")
                failures.append((key, outcome.kind, outcome.detail))
        except Exception as e:
            print(f"      -> EXCEPTION {e}")
            failures.append((key, "exception", str(e)))
    print()
    if failures:
        print("FAILED capabilities (do not promote to VERIFIED):")
        for cap, kind, detail in failures:
            print(f"  {cap}: {kind}: {detail[:160]}")
        return 1
    print(f"All smoked capabilities passed. Update VERIFIED in app/adapters/{slug}.py.")
    return 0


def main_for(slug: str, adapter_cls, payloads: dict[str, dict], credentialed_fn, verified: set[str]) -> int:
    return run(slug, adapter_cls, payloads, credentialed_fn(get_settings()), verified, sys.argv[1:])
