"""Provider health verdicts from real attempts."""

import time
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .config import get_settings
from .models import ApiRun, ProviderAttempt

WINDOW_DAYS = 30
RECENT_MINUTES = 60
ANSWERED = {"succeeded", "no_match"}
OWN_ACCOUNT_ERRORS = ("out of credits", "subscription is paused", "plan limit reached", "balance exhausted",
                      "credits are exhausted", "could not cover this purchase", "rejected the platform credentials")


def _own_account_error(outcome: str, detail: str | None) -> bool:
    low = (detail or "").lower()
    return outcome == "provider_error" and any(m in low for m in OWN_ACCOUNT_ERRORS)


def _p50(values: list[int]) -> int | None:
    if not values:
        return None
    values = sorted(values)
    return values[len(values) // 2]


HEALTH_STATUSES = ("healthy", "stable", "degraded", "outage", "unknown")


def unknown_health() -> dict:
    return {"status": "unknown", "latency_ms_p50": None}


def _attempt_rows(db: Session, provider: str, capability: str | None, endpoint: str | None, since: datetime):
    q = (db.query(ProviderAttempt.outcome, ProviderAttempt.duration_ms, ProviderAttempt.detail)
         .join(ApiRun, ApiRun.id == ProviderAttempt.run_id)
         .filter(ProviderAttempt.provider == provider, ProviderAttempt.created_at >= since))
    if capability is not None:
        q = q.filter(ApiRun.capability == capability)
    if endpoint is not None:
        q = q.filter(ApiRun.endpoint == endpoint)
    return [r for r in q.all() if not _own_account_error(r.outcome, r.detail)]


def health(db: Session | None, provider: str, *, capability: str | None = None, endpoint: str | None = None,
           provider_stats: dict | None = None) -> dict:
    """The public verdict and typical latency. Measured from our own attempts
    in live mode; a provider's published run stats (Apify actors) stand in
    when we have none of our own; unknown otherwise. The rates behind the
    verdict are never returned."""
    if db is not None and get_settings().enable_live_providers:
        now = datetime.now(timezone.utc)
        rows = _attempt_rows(db, provider, capability, endpoint, now - timedelta(days=WINDOW_DAYS))
        if rows:
            recent = _attempt_rows(db, provider, capability, endpoint, now - timedelta(minutes=RECENT_MINUTES))
            answered = [r for r in rows if r.outcome in ANSWERED]
            rate = len(answered) / len(rows)
            status = "unknown"
            if len(recent) >= 3:
                r_rate = sum(1 for r in recent if r.outcome in ANSWERED) / len(recent)
                status = "healthy" if r_rate >= 0.8 else ("outage" if r_rate == 0 else "degraded")
            elif len(rows) >= 5:
                status = "stable" if rate >= 0.9 else ("degraded" if rate >= 0.5 else "outage")
            elif rows and rate >= 0.9 and len(recent) >= 1:
                status = "healthy"
            lat = [r.duration_ms for r in answered if r.duration_ms is not None]
            return {"status": status, "latency_ms_p50": _p50(lat)}
    if provider_stats and provider_stats.get("TOTAL"):
        total = int(provider_stats.get("TOTAL") or 0)
        ok = int(provider_stats.get("SUCCEEDED") or 0)
        if total >= 20:
            rate = ok / total
            status = "stable" if rate >= 0.9 else ("degraded" if rate >= 0.5 else "outage")
            return {"status": status, "latency_ms_p50": None}
    return unknown_health()


ROUTING_WINDOW_HOURS = 6
ROUTING_MIN_ATTEMPTS = 3
ROUTING_CACHE_SECONDS = 60
_routing_cache: dict[tuple[str, str], tuple[float, str]] = {}
RECENT_FAILURE_MINUTES = 5
FAILED = {"provider_error", "provider_timeout"}


def _latest_attempt_failed(db: Session, provider: str, capability: str) -> bool:
    since = datetime.now(timezone.utc) - timedelta(minutes=RECENT_FAILURE_MINUTES)
    rows = (db.query(ProviderAttempt.outcome, ProviderAttempt.detail)
            .join(ApiRun, ApiRun.id == ProviderAttempt.run_id)
            .filter(ProviderAttempt.provider == provider, ApiRun.capability == capability,
                    ProviderAttempt.created_at >= since)
            .order_by(ProviderAttempt.created_at.desc()).limit(5).all())
    rows = [r for r in rows if not _own_account_error(r.outcome, r.detail)]
    return bool(rows) and rows[0].outcome in FAILED


def note_attempt(provider: str, capability: str | None, outcome: str) -> None:
    """Drop a cached verdict the attempt just contradicted, so the next run in
    the same batch routes on it instead of on a verdict up to a minute old."""
    hit = _routing_cache.get((provider, capability or ""))
    if hit and (outcome in FAILED) != (hit[1] in ("degraded", "outage")):
        _routing_cache.pop((provider, capability or ""), None)


def routing_status(db: Session | None, provider: str, capability: str) -> str:
    """healthy, degraded, outage or unknown for one provider on one capability,
    from its recent real attempts. Cached briefly: every run asks."""
    if db is None or not get_settings().enable_live_providers:
        return "unknown"
    key = (provider, capability)
    hit = _routing_cache.get(key)
    if hit and time.monotonic() - hit[0] < ROUTING_CACHE_SECONDS:
        return hit[1]
    since = datetime.now(timezone.utc) - timedelta(hours=ROUTING_WINDOW_HOURS)
    rows = _attempt_rows(db, provider, capability, None, since)
    if len(rows) < ROUTING_MIN_ATTEMPTS:
        status = "unknown"
    else:
        rate = sum(1 for r in rows if r.outcome in ANSWERED) / len(rows)
        status = "healthy" if rate >= 0.8 else ("outage" if rate == 0 else "degraded")
    if status in ("unknown", "healthy") and _latest_attempt_failed(db, provider, capability):
        status = "degraded"
    _routing_cache[key] = (time.monotonic(), status)
    return status
