
from app.routing import choose, rank


def order(health=None, strategy="best_value"):
    return [c.provider for c in rank("seo.serp", strategy, None, health=health)]


def test_without_health_the_strategy_order_holds():
    assert order()[:2] == ["dataforseo", "apify"]
    assert order(lambda p: "healthy")[:2] == ["dataforseo", "apify"]
    assert order(lambda p: "unknown")[:2] == ["dataforseo", "apify"]


def test_degraded_provider_moves_behind_healthy_ones():
    ranked = rank("seo.serp", "best_value", None,
                  health=lambda p: "degraded" if p == "dataforseo" else "healthy")
    assert [c.provider for c in ranked][-1] == "dataforseo"
    assert ranked[0].provider == "apify"
    assert "moved to the back: dataforseo (degraded)" in ranked[0].reason


def test_outage_goes_behind_degraded():
    verdicts = {"dataforseo": "outage", "apify": "degraded"}
    providers = order(lambda p: verdicts.get(p, "healthy"))
    assert providers.index("apify") < providers.index("dataforseo")
    assert providers[-1] == "dataforseo"


def test_every_strategy_is_demoted():
    for strategy in ("cheapest", "fastest", "highest_success_rate", "best_value"):
        assert order(lambda p: "outage" if p == "dataforseo" else "healthy", strategy)[-1] == "dataforseo", strategy


def test_a_pinned_provider_runs_whatever_its_health():
    pick = choose("seo.serp", "dataforseo", "best_value", None, health=lambda p: "outage")
    assert pick.provider == "dataforseo"


def test_failed_attempts_reorder_the_next_run(signed_up, monkeypatch):
    from app import metrics
    from app.config import get_settings

    live = get_settings().model_copy(update={"enable_live_providers": True})
    monkeypatch.setattr(metrics, "get_settings", lambda: live)

    def serp(keyword):
        return signed_up["client"].post("/v1/run", json={"capability": "seo.serp", "input": {"keyword": keyword}},
                                        headers=signed_up["headers"]).json()

    first = serp("best crm")
    assert first["attempts"][0]["provider"] == "dataforseo"

    for i in range(3):
        r = signed_up["client"].post("/v1/run", json={"capability": "seo.serp", "input": {"keyword": f"fail:dataforseo crm {i}"},
                                                      "routing": {"provider": "dataforseo"}},
                                     headers=signed_up["headers"]).json()
        assert [a["outcome"] for a in r["attempts"]][:1] == ["provider_error"], r
    metrics._routing_cache.clear()

    r = serp("best crm again")
    assert r["status"] == "succeeded"
    assert r["attempts"][0]["provider"] == "apify"
    assert "moved to the back: dataforseo" in r["routing_reason"]


def test_one_failure_moves_the_provider_back_for_the_next_run_in_a_batch(signed_up, monkeypatch):
    from app import metrics
    from app.config import get_settings

    live = get_settings().model_copy(update={"enable_live_providers": True})
    monkeypatch.setattr(metrics, "get_settings", lambda: live)
    metrics._routing_cache.clear()

    def serp(keyword, **routing):
        return signed_up["client"].post("/v1/run", json={"capability": "seo.serp", "input": {"keyword": keyword},
                                                         "routing": routing},
                                        headers=signed_up["headers"]).json()

    for i in range(4):
        assert serp(f"warm {i}")["attempts"][0]["provider"] == "dataforseo"
    serp("cache the healthy verdict")
    r = serp("fail:dataforseo crm")
    assert r["attempts"][0] == {**r["attempts"][0], "provider": "dataforseo", "outcome": "provider_error"}

    r = serp("next refresh in the batch")
    assert r["status"] == "succeeded"
    assert [a["provider"] for a in r["attempts"]] == ["apify"]
    assert "moved to the back: dataforseo (degraded)" in r["routing_reason"]

    pinned = serp("pinned answer", provider="dataforseo")
    assert pinned["status"] == "succeeded" and pinned["provider"] == "dataforseo"
    assert serp("after recovery")["attempts"][0]["provider"] == "dataforseo"


def test_a_failure_older_than_the_window_is_forgotten(signed_up, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app import metrics
    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import ProviderAttempt

    live = get_settings().model_copy(update={"enable_live_providers": True})
    monkeypatch.setattr(metrics, "get_settings", lambda: live)
    metrics._routing_cache.clear()
    r = signed_up["client"].post("/v1/run", json={"capability": "seo.serp", "input": {"keyword": "fail:dataforseo old"}},
                                 headers=signed_up["headers"]).json()
    db = SessionLocal()
    try:
        old = datetime.now(timezone.utc) - timedelta(minutes=metrics.RECENT_FAILURE_MINUTES + 1)
        db.query(ProviderAttempt).filter_by(run_id=r["run_id"]).update({"created_at": old})
        db.commit()
        metrics._routing_cache.clear()
        assert metrics.routing_status(db, "dataforseo", "seo.serp") == "unknown"
    finally:
        db.close()


def test_verdict_needs_three_recent_attempts(signed_up, monkeypatch):
    from app import metrics
    from app.config import get_settings
    from app.db import SessionLocal

    live = get_settings().model_copy(update={"enable_live_providers": True})
    monkeypatch.setattr(metrics, "get_settings", lambda: live)
    db = SessionLocal()
    try:
        assert metrics.routing_status(db, "dataforseo", "seo.serp") == "unknown"
        assert metrics.routing_status(None, "dataforseo", "seo.serp") == "unknown"
    finally:
        db.close()
