"""python -m app.smoke.scrapecreators  (needs SCRAPECREATORS_API_KEY; about 10 credits)"""
from ..adapters.scrapecreators import VERIFIED, ScrapeCreatorsAdapter
from ._runner import main_for

PAYLOADS = {
    "social.profile": {"platform": "x", "handle": "AnthropicAI"},
    "social.posts": {"platform": "x", "handle": "AnthropicAI", "limit": 3},
    "social.search": {"platform": "reddit", "query": "best crm for startups", "limit": 3},
    "ads.search": {"query": "crm software", "limit": 3},
}
if __name__ == "__main__":
    raise SystemExit(main_for("scrapecreators", ScrapeCreatorsAdapter, PAYLOADS,
                              lambda s: bool(s.scrapecreators_api_key), VERIFIED))
