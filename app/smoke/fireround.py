"""python -m app.smoke.fireround  (needs FIRECRAWL_API_KEY + APIFY_API_TOKEN)"""
from ..adapters.fireround import VERIFIED, FireroundAdapter
from ._runner import main_for

PAYLOADS = {
    "funding.rounds": {"days": 3, "limit": 5, "live_limit": 0},
    "funding.rounds:live": {"days": 3, "limit": 5, "live_limit": 3},
}
if __name__ == "__main__":
    raise SystemExit(main_for("fireround", FireroundAdapter, PAYLOADS,
                              lambda s: bool(s.firecrawl_api_key and s.apify_api_token), VERIFIED))
