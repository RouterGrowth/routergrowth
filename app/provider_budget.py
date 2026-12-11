"""Monthly credit pools on provider plans."""

import time
from datetime import datetime, timezone

from sqlalchemy import func

from .config import get_settings
from .models import ProviderAttempt

CACHE_TTL_S = 60
_cache: dict[str, tuple[float, bool]] = {}


def _cycle_start(now: datetime, day: int) -> datetime:
    day = max(1, min(int(day or 1), 28))
    start = now.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
    if start > now:
        month, year = (now.month - 1, now.year) if now.month > 1 else (12, now.year - 1)
        start = start.replace(year=year, month=month)
    return start


def _pool(provider: str) -> tuple[int, int, float] | None:
    """(credits in the pool, reserve %, USD per credit), or None when unguarded."""
    s = get_settings()
    if provider == "apollo" and s.apollo_monthly_credits > 0:
        from .adapters.apollo import CREDIT_USD
        return s.apollo_monthly_credits, s.apollo_credit_reserve_pct, CREDIT_USD
    return None


def credits_used(db, provider: str, now: datetime | None = None) -> float:
    pool = _pool(provider)
    if pool is None:
        return 0.0
    now = now or datetime.now(timezone.utc)
    start = _cycle_start(now, get_settings().apollo_cycle_day)
    spent = (db.query(func.coalesce(func.sum(ProviderAttempt.cost_micro), 0))
             .filter(ProviderAttempt.provider == provider, ProviderAttempt.created_at >= start).scalar()) or 0
    return spent / (pool[2] * 1_000_000)


SPENT = "has used this month's platform credits"


def spent_note(provider: str) -> str:
    """Why the router leaves this provider out, as the run's error, its receipt and inspect word it."""
    return f"{provider} {SPENT}; it is skipped until the next cycle."


def exhausted(db, provider: str) -> bool:
    """True once this cycle's credits reach the pool less the reserve."""
    pool = _pool(provider)
    if pool is None:
        return False
    hit = _cache.get(provider)
    if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
        return hit[1]
    credits, reserve_pct, _ = pool
    out = credits_used(db, provider) >= credits * (100 - reserve_pct) / 100
    _cache[provider] = (time.monotonic(), out)
    return out
