
import pytest

from app.catalog import CAPABILITIES, coverage, effective_status, provider_status, wired_providers
from app.config import get_settings

pytestmark = pytest.mark.usefixtures("reference_rate")




def test_provider_status_is_derived():
    assert provider_status("apify") == "live" and provider_status("dataforseo") == "live"
    assert provider_status("leadmagic") == "live"
    assert provider_status("predictleads") == "ready"
    assert provider_status("hunter") == "ready"
    assert provider_status("findymail") == "live"
    assert provider_status("peopledatalabs") == "planned"
    assert provider_status("apollo") == "live"


def test_coverage_lists_platforms_per_provider():
    cov = coverage("social.posts")
    assert set(cov["apify"]) == {"x", "reddit", "linkedin", "instagram", "tiktok", "youtube", "facebook"}
    assert coverage("seo.serp") == {"dataforseo": ["google", "bing"], "apify": []}
    assert coverage("aeo.answer") == {"dataforseo": ["chatgpt", "claude", "gemini", "perplexity"]}
    assert coverage("social.comments") == {"apify": ["youtube", "tiktok", "instagram", "linkedin", "reddit", "x"]}
    assert coverage("social.post") == {"apify": ["x", "reddit", "linkedin", "instagram", "tiktok", "youtube", "facebook"]}
    assert coverage("social.profile_search") == {"apify": ["x", "instagram", "tiktok", "youtube"]}
    assert coverage("social.followers") == {"apify": ["x", "instagram", "tiktok"]}
    assert coverage("social.transcript") == {"apify": ["youtube", "tiktok", "instagram"]}
    assert coverage("social.contact") == {"apify": ["instagram", "youtube", "facebook"]}
    assert coverage("local.place") == {"apify": []} and effective_status("local.place") == "live"
    assert coverage("reviews.search") == {"apify": ["google_maps", "yelp"]}
    assert coverage("person.enrich") == {"apify": [], "apollo": []}
    assert coverage("company.search") == {"apify": [], "apollo": [], "icypeas": []}
    assert effective_status("person.enrich") == "live" and effective_status("company.search") == "live"
    assert effective_status("company.enrich") == "live" and "apify" in wired_providers("company.enrich")




def test_discover_ranks_live_first_and_matches_words(client):
    items = client.post("/v1/discover", json={"query": "find work email", "limit": 5}).json()["items"]
    slugs = [i["capability"] for i in items]
    assert "ads.spend_estimate" not in slugs
    assert slugs[0] == "contact.find"
    assert items[0]["score"] is not None and items[0]["hint"].startswith("routergrowth inspect")
    chat = client.post("/v1/discover", json={"query": "what does chatgpt answer about my brand", "limit": 3}).json()["items"]
    assert chat[0]["capability"] == "aeo.answer"
    maps = client.post("/v1/discover", json={"query": "google maps reviews", "limit": 3}).json()["items"]
    assert {maps[0]["capability"], maps[1]["capability"]} >= {"reviews.search"}
    tweets = client.post("/v1/discover", json={"query": "tweets mentioning a keyword", "limit": 3}).json()["items"]
    assert tweets[0]["capability"] in ("social.search", "social.posts")
    live = client.post("/v1/discover", json={"query": "backlinks", "limit": 3}).json()["items"]
    assert live[0]["capability"] == "seo.backlinks" and live[0]["status"] == "live"
    links = client.post("/v1/discover", json={"query": "who links to my competitor's site", "limit": 5}).json()["items"]
    assert links[0]["capability"] == "seo.backlinks"
    rivals = client.post("/v1/discover", json={"query": "which domains compete with mine on google", "limit": 5}).json()["items"]
    assert "seo.competitors" in [i["capability"] for i in rivals[:3]]




def test_new_social_and_place_capabilities_run_in_the_sandbox_and_stay_unlisted(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    runs = {
        "social.post": {"url": "https://www.reddit.com/r/startups/comments/1k2vnz0/"},
        "social.profile_search": {"platform": "tiktok", "query": "skincare creator", "limit": 3},
        "social.followers": {"platform": "x", "handle": "openrouter", "limit": 3},
        "social.transcript": {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"},
        "social.contact": {"platform": "youtube", "handle": "@mkbhd"},
        "local.place": {"place": "ChIJN1t_tDeuEmsRUsoyG83frY4", "contacts": True},
    }
    listed = {i["capability"] for i in c.get("/v1/catalog/capabilities").json()["items"]}
    for slug, payload in runs.items():
        assert slug not in listed, slug
        found = c.post("/v1/discover", json={"query": slug.replace(".", " ").replace("_", " "), "limit": 20}).json()["items"]
        assert slug not in [i.get("capability") for i in found], slug
        spec = c.post("/v1/inspect", headers=h, json={"capability": slug}).json()
        assert spec["capability"] == slug and spec["offers"][0]["provider"] == "apify", spec
        assert spec["offers"][0]["verified"] is False and "provisional" in spec["offers"][0]["price"]["note"]
        r = c.post("/v1/run", headers=h, json={"capability": slug, "input": payload, "routing": {"max_cost": "1.00"}})
        assert r.status_code == 200, (slug, r.text)
        assert r.json()["status"] == "succeeded", (slug, r.json())
    assert c.post("/v1/run", headers=h, json={"capability": "social.followers", "routing": {"max_cost": "1.00"},
                                              "input": {"platform": "x", "handle": "a", "direction": "sideways"}}).status_code == 400
