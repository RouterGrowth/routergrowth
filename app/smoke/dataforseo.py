"""Smoke-test every wired DataForSEO capability with real calls."""

import json
import sys

from ..adapters.dataforseo import VERIFIED, DataForSEOAdapter, paths_for
from ..catalog.seed import micro_to_str
from ..config import get_settings

SMOKE_PAYLOADS: dict[str, dict] = {
    "seo.serp": {"keyword": "best crm for startups"},
    "seo.serp:bing": {"keyword": "best crm for startups", "engine": "bing"},
    "web.search": {"query": "routergrowth openrouter for growth", "limit": 5},
    "seo.keywords": {"keyword": "crm software", "limit": 10},
    "seo.backlinks": {"domain": "routergrowth.com", "limit": 5},
    "seo.domain_overview": {"domain": "openrouter.ai"},
    "seo.ranked_keywords": {"domain": "openrouter.ai", "limit": 10},
    "seo.competitors": {"domain": "openrouter.ai", "limit": 5},
    "seo.page_audit": {"url": "https://www.routergrowth.com/pricing"},
    "company.technologies": {"domain": "routergrowth.com"},
    "aeo.answer": {"prompt": "What is the best CRM for a bootstrapped startup?", "assistant": "chatgpt"},
    "aeo.answer:claude": {"prompt": "What is the best CRM for a bootstrapped startup?", "assistant": "claude"},
    "aeo.answer:gemini": {"prompt": "What is the best CRM for a bootstrapped startup?", "assistant": "gemini"},
    "aeo.answer:perplexity": {"prompt": "What is the best CRM for a bootstrapped startup?", "assistant": "perplexity"},
    "local.places": {"query": "coworking space", "location": "Lyon,Auvergne-Rhone-Alpes,France", "limit": 5},
    "news.search": {"query": "OpenAI", "limit": 5},
    "aeo.keywords": {"keywords": ["best crm for startups", "openrouter"]},
    "aeo.mentions": {"domain": "openrouter.ai", "platform": "google", "limit": 3},
    "aeo.mentions:chatgpt": {"keyword": "openrouter", "platform": "chatgpt", "limit": 3},
}


def provider_cost(resp) -> float:
    total = 0.0
    for r in resp.payload.get("responses", []):
        for t in (r.get("body") or {}).get("tasks") or []:
            total += float(t.get("cost") or 0)
    return total


def main(argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting before any spend.")
        return 2
    if not (s.dataforseo_login and s.dataforseo_password):
        print("DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD are not set; aborting before any spend.")
        return 2

    only = set(argv)
    failures = []
    for key, payload in SMOKE_PAYLOADS.items():
        cap = key.split(":")[0]
        if only and key not in only and cap not in only:
            continue
        tag = "verified" if cap in VERIFIED else "NEW"
        print(f"RUN   {key} [{tag}] {paths_for(cap, payload)} ...", flush=True)
        adapter = DataForSEOAdapter(0)
        try:
            adapter.validate_input(cap, payload)
            quote = adapter.quote(cap, payload)
            resp = adapter.execute(cap, payload, None)
            outcome = adapter.classify(cap, resp)
            cost = provider_cost(resp)
            margin = f"{quote.price_micro / 1_000_000 / cost:.1f}x" if cost else "n/a"
            line = (f"      -> {outcome.kind} in {resp.duration_ms} ms | provider cost ${cost:.4f}"
                    f" | our quote ${micro_to_str(quote.price_micro)} ({margin})")
            if outcome.kind == "succeeded":
                result = adapter.normalize(cap, resp)
                print(f"{line}\n      {json.dumps(result, default=str)[:400]}")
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
    print("All smoked capabilities passed. Update VERIFIED in app/adapters/dataforseo.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
