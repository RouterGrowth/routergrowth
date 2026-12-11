
import pytest

from app.adapters import get_adapter
from app.config import get_settings
from app.errors import ApiError
from app.routing import choose, rank


@pytest.fixture()
def live_mode(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("APIFY_API_TOKEN", "apify_test_token")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_sandbox_still_routes_mock_providers():
    get_settings.cache_clear()
    providers = [c.provider for c in rank("social.posts", "best_value", None)]
    assert "scrapecreators" in providers


def test_live_mode_routes_only_live_adapters(live_mode):
    for cap in ("social.posts", "social.profile", "ads.search",
                "seo.serp", "web.search", "web.scrape"):
        providers = [c.provider for c in rank(cap, "best_value", None)]
        assert providers == ["apify"], cap


def test_live_mode_refuses_capabilities_without_live_adapter(live_mode):
    with pytest.raises(ApiError) as e:
        rank("contact.find", "best_value", None)
    assert e.value.code == "provider_not_available"


def test_live_mode_without_token_refuses_everything(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.delenv("APIFY_API_TOKEN", raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(ApiError):
            rank("social.posts", "best_value", None)
    finally:
        get_settings.cache_clear()


def test_live_mode_routes_creative_to_fal(live_mode, monkeypatch):
    monkeypatch.setenv("FAL_KEY", "fal_test_key")
    get_settings.cache_clear()
    for cap in ("creative.image", "creative.image_edit", "creative.upscale",
                "creative.remove_background", "creative.video", "creative.speech"):
        assert [c.provider for c in rank(cap, "best_value", None)] == ["fal"], cap


def test_live_mode_gate_follows_the_catalog_not_the_seed(live_mode):
    with pytest.raises(ApiError) as e:
        rank("company.signals", "best_value", None)
    assert e.value.code == "provider_not_available" and "coming_soon" in e.value.message










def test_development_deployment_labels_inspect_run_and_watch_simulated(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    body = c.post("/v1/inspect", json={"capability": "web.search"}, headers=h).json()
    assert body["simulated"] is True and body["sandbox"] is True
    r = c.post("/v1/watch", json={"name": "Acme postings", "capability": "company.jobs",
                                  "input": {"company": "Acme", "limit": 5}, "routing": {"max_cost": "0.20"}}, headers=h)
    assert r.status_code == 201, r.text
    receipt = r.json()["run"]
    assert receipt["simulated"] is True
    assert c.get(f"/v1/runs/{receipt['run_id']}", headers=h).json()["simulated"] is True
    assert c.get("/v1/runs", headers=h).json()["items"][0]["simulated"] is True
