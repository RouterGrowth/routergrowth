"""Smoke-test every wired Apify combo with real actor runs."""

import json
import sys

from ..adapters.apify import ACTORS, VERIFIED, ApifyAdapter, actor_id
from ..config import get_settings

SMOKE_PAYLOADS: dict[tuple[str, str], dict] = {
    ("social.posts", "x"): {"platform": "x", "handle": "AnthropicAI", "limit": 2},
    ("social.posts", "reddit"): {"platform": "reddit", "handle": "r/startups", "limit": 2},
    ("social.posts", "linkedin"): {"platform": "linkedin", "handle": "satyanadella", "limit": 2},
    ("social.posts", "instagram"): {"platform": "instagram", "handle": "instagram", "limit": 2},
    ("social.posts", "tiktok"): {"platform": "tiktok", "handle": "tiktok", "limit": 2},
    ("social.posts", "youtube"): {"platform": "youtube", "handle": "@mkbhd", "limit": 2},
    ("social.posts", "facebook"): {"platform": "facebook", "handle": "cern", "limit": 2},
    ("social.profile", "x"): {"platform": "x", "handle": "AnthropicAI", "limit": 1},
    ("social.profile", "instagram"): {"platform": "instagram", "handle": "instagram"},
    ("social.profile", "tiktok"): {"platform": "tiktok", "handle": "tiktok"},
    ("social.profile", "linkedin"): {"platform": "linkedin", "handle": "satyanadella"},
    ("social.profile", "youtube"): {"platform": "youtube", "handle": "@mkbhd"},
    ("social.profile", "facebook"): {"platform": "facebook", "handle": "cern"},
    ("ads.search", "*"): {"query": "crm software", "limit": 3},
    ("ads.search", "google"): {"platform": "google", "query": "hubspot.com", "limit": 3},
    ("seo.serp", "*"): {"keyword": "best crm for startups"},
    ("web.search", "*"): {"query": "routergrowth", "limit": 5},
    ("web.scrape", "*"): {"url": "https://www.routergrowth.com/pricing"},
    ("social.search", "x"): {"platform": "x", "query": "openrouter", "limit": 3},
    ("social.search", "linkedin"): {"platform": "linkedin", "query": "AI agents growth", "limit": 2},
    ("social.search", "reddit"): {"platform": "reddit", "query": "best crm for startups", "limit": 2},
    ("social.search", "youtube"): {"platform": "youtube", "query": "cold email tips", "limit": 2},
    ("social.search", "tiktok"): {"platform": "tiktok", "query": "startup marketing", "limit": 2},
    ("social.search", "instagram"): {"platform": "instagram", "query": "startuplife", "limit": 2},
    ("social.search", "facebook"): {"platform": "facebook", "query": "cold email", "limit": 2},
    ("social.comments", "youtube"): {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "limit": 3},
    ("social.comments", "tiktok"): {"url": "https://www.tiktok.com/@tiktok/video/7106594312292453675", "limit": 3},
    ("social.comments", "instagram"): {"url": "https://www.instagram.com/p/CxHCzO2MjP-/", "limit": 3},
    ("social.comments", "linkedin"): {
        "url": "https://www.linkedin.com/posts/microsoft-events_microsoft-build-has-arrived-in-seattle-and-ugcPost-7329991434395160578",
        "limit": 3},
    ("social.comments", "reddit"): {"url": "https://www.reddit.com/r/ChatGPT/comments/1epeshq/these_are_all_ai/", "limit": 3},
    ("reviews.search", "*"): {"place": "https://www.google.com/maps/place/?q=place_id:ChIJN1t_tDeuEmsRUsoyG83frY4", "limit": 3},
    ("people.search", "*"): {"titles": ["Head of Sales"], "company_headcount": ["51-200"], "locations": ["France"],
                             "industries": ["SaaS"], "limit": 5},
    ("company.jobs", "*"): {"company": "https://www.linkedin.com/company/openrouter/", "limit": 3},
    ("reviews.search", "yelp"): {"place": "https://www.yelp.com/biz/prince-street-pizza-new-york-2", "limit": 3},
    ("local.places", "*"): {"query": "coworking space", "location": "Lyon, France", "limit": 3},
    ("person.enrich", "*"): {"profile_url": "https://www.linkedin.com/in/williamhgates"},
    ("company.enrich", "*"): {"domain": "netflix.com"},
    ("company.search", "*"): {"query": "marketing agency", "location": "Lyon", "limit": 3},
    ("social.comments", "x"): {"url": "https://x.com/Nike/status/1981345445986402472", "limit": 3},
    ("social.post", "x"): {"url": "https://x.com/elonmusk/status/1728108619189874825"},
    ("social.post", "reddit"): {"url": "https://www.reddit.com/r/ChatGPT/comments/1epeshq/these_are_all_ai/"},
    ("social.post", "linkedin"): {
        "url": "https://www.linkedin.com/posts/microsoft-events_microsoft-build-has-arrived-in-seattle-and-ugcPost-7329991434395160578"},
    ("social.post", "instagram"): {"url": "https://www.instagram.com/p/CxHCzO2MjP-/"},
    ("social.post", "tiktok"): {"url": "https://www.tiktok.com/@tiktok/video/7106594312292453675"},
    ("social.post", "youtube"): {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
    ("social.post", "facebook"): {"url": "https://www.facebook.com/100064792144187/posts/1315686150601111"},
    ("social.profile_search", "x"): {"platform": "x", "query": "cold email", "limit": 3},
    ("social.profile_search", "instagram"): {"platform": "instagram", "query": "coffee roaster", "limit": 3},
    ("social.profile_search", "tiktok"): {"platform": "tiktok", "query": "startup marketing", "limit": 3},
    ("social.profile_search", "youtube"): {"platform": "youtube", "query": "cold email", "limit": 3},
    ("social.followers", "x"): {"platform": "x", "handle": "AnthropicAI", "limit": 5},
    ("social.followers", "instagram"): {"platform": "instagram", "handle": "natgeo", "limit": 5},
    ("social.followers", "tiktok"): {"platform": "tiktok", "handle": "khaby.lame", "limit": 5},
    ("social.transcript", "youtube"): {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "language": "en"},
    ("social.transcript", "tiktok"): {"url": "https://www.tiktok.com/@stoolpresidente/video/7488736374602927402"},
    ("social.transcript", "instagram"): {"url": "https://www.instagram.com/reel/CigMSGeD4Hd/"},
    ("social.contact", "youtube"): {"platform": "youtube", "handle": "@mkbhd"},
    ("social.contact", "instagram"): {"platform": "instagram", "handle": "natgeo"},
    ("social.contact", "facebook"): {"platform": "facebook", "handle": "cern"},
    ("local.place", "*"): {"place": "ChIJN1t_tDeuEmsRUsoyG83frY4", "contacts": True},
}

EXTRA_COMBOS: list[tuple[str, str, dict]] = [
    ("social.posts", "linkedin (company page)",
     {"platform": "linkedin", "handle": "company/microsoft", "limit": 2}),
]


def _run(adapter: ApifyAdapter, cap: str, label: str, payload: dict, passed: list, failures: list) -> None:
    try:
        payload = adapter.validate_input(cap, payload)
        quote = adapter.quote(cap, payload)
        resp = adapter.execute(cap, payload, None)
        outcome = adapter.classify(cap, resp)
        line = f"      -> {outcome.kind} in {resp.duration_ms} ms | quote ${quote.price_micro / 1e6:.4f}"
        if outcome.kind == "succeeded":
            result = adapter.normalize(cap, resp)
            print(f"{line}\n      {json.dumps(result, default=str)[:300]}")
            passed.append(f"{cap}:{label}")
        else:
            print(f"{line} ({outcome.detail})")
            failures.append((cap, label, outcome.kind, outcome.detail))
    except Exception as e:
        print(f"      -> EXCEPTION {e}")
        failures.append((cap, label, "exception", str(e)))


def main(argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting before any spend.")
        return 2
    if not s.apify_api_token:
        print("APIFY_API_TOKEN is not set; aborting before any spend.")
        return 2

    only_new = "--new" in argv
    only = {a for a in argv if not a.startswith("--")}
    failures, passed = [], []
    for cap, platforms in ACTORS.items():
        seen_actors = set()
        for platform in platforms:
            key = (cap, platform) if (cap, platform) in SMOKE_PAYLOADS else (cap, "*")
            payload = SMOKE_PAYLOADS.get(key)
            actor = actor_id(cap, platform, payload or {})
            if actor in seen_actors:
                continue
            seen_actors.add(actor)
            if only and f"{cap}:{platform}" not in only and f"{cap}:*" not in only and cap not in only:
                continue
            verified = (cap, platform) in VERIFIED
            if only_new and verified:
                continue
            if payload is None:
                print(f"SKIP  {cap}:{platform} (no smoke payload defined)")
                continue
            print(f"RUN   {cap}:{platform} [{'verified' if verified else 'NEW'}] actor={actor} ...", flush=True)
            _run(ApifyAdapter(0), cap, platform, payload, passed, failures)
    for cap, label, payload in EXTRA_COMBOS:
        if only and cap not in only and f"{cap}:{payload.get('platform')}" not in only:
            continue
        if only_new and (cap, payload["platform"]) in VERIFIED:
            continue
        actor = actor_id(cap, payload["platform"], payload)
        verified = (cap, payload["platform"]) in VERIFIED
        print(f"RUN   {cap}:{label} [{'verified' if verified else 'NEW'}] actor={actor} ...", flush=True)
        _run(ApifyAdapter(0), cap, label, payload, passed, failures)

    print()
    print("PASSED:", ", ".join(passed) or "none")
    if failures:
        print("FAILED combos (do not promote to VERIFIED):")
        for cap, platform, kind, detail in failures:
            print(f"  {cap}:{platform}: {kind}: {detail[:160]}")
        return 1
    print("All smoked combos passed. Update VERIFIED in app/adapters/apify.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
