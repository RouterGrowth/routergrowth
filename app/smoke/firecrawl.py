"""python -m app.smoke.firecrawl  (needs FIRECRAWL_API_KEY; about 10 credits: scrape 1, search 2, extract 5, news 2)"""
from ..adapters.firecrawl import VERIFIED, FirecrawlAdapter
from ._runner import main_for

PAYLOADS = {
    "web.scrape": {"url": "https://www.routergrowth.com/pricing"},
    "web.search": {"query": "routergrowth openrouter for growth", "limit": 5},
    "web.extract": {"url": "https://www.navy.mil/Leadership/", "template": "leadership_page"},
    "news.search": {"query": "NAVWAR PEO C4I", "limit": 5},
}
if __name__ == "__main__":
    raise SystemExit(main_for("firecrawl", FirecrawlAdapter, PAYLOADS, lambda s: bool(s.firecrawl_api_key), VERIFIED))
