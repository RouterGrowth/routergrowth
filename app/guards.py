"""Spend guards: workspace controls checked before every reservation."""

from datetime import datetime, time, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import billing
from .errors import err
from .models import ApiRun, ModelUsage, SpendGuard

TERMINAL = {"succeeded", "no_match", "failed", "timed_out", "cancelled", "blocked"}


def day_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return datetime.combine(now.date(), time.min, tzinfo=timezone.utc)


def get_guard(db: Session, organization_id: str) -> SpendGuard:
    row = db.query(SpendGuard).filter_by(organization_id=organization_id).first()
    if row is None:
        row = SpendGuard(organization_id=organization_id, enabled=False)
        db.add(row)
        db.commit()
    return row


def set_guard(db: Session, organization_id: str, enabled: bool, daily_limit_micro: int,
              per_run_limit_micro: int | None = ...) -> SpendGuard:
    if daily_limit_micro < 10_000:
        raise err("invalid_request", "daily_limit must be at least $0.01.")
    if per_run_limit_micro is not ... and per_run_limit_micro is not None and per_run_limit_micro < 1_000:
        raise err("invalid_request", "per_run_limit must be at least $0.001, or null to disable it.")
    row = get_guard(db, organization_id)
    row.enabled, row.daily_limit_micro = enabled, daily_limit_micro
    if per_run_limit_micro is not ...:
        row.per_run_limit_micro = per_run_limit_micro
    db.commit()
    return row


def model_spent_today_micro(db: Session, organization_id: str) -> int:
    """The agent model's share of today's spend: what the wallet paid for the
    tokens booked since UTC midnight. On the unlimited team workspace nothing
    is paid, so it is what they would have cost, as for its runs."""
    amount = ModelUsage.charged_micro if billing.unlimited(organization_id) else ModelUsage.billed_micro
    return int(db.query(func.coalesce(func.sum(amount), 0)).filter(
        ModelUsage.organization_id == organization_id, ModelUsage.created_at >= day_start()).scalar() or 0)


def spent_today_micro(db: Session, organization_id: str) -> int:
    settled = db.query(func.coalesce(func.sum(ApiRun.charged_micro), 0)).filter(
        ApiRun.organization_id == organization_id, ApiRun.created_at >= day_start()).scalar() or 0
    wallet = billing.get_or_create_wallet(db, organization_id)
    return int(settled) + int(wallet.reserved_micro or 0) + model_spent_today_micro(db, organization_id)


def daily_left_micro(db: Session, organization_id: str) -> int | None:
    """What is left under the daily cap today, never under zero. None when the cap is off."""
    g = db.query(SpendGuard).filter_by(organization_id=organization_id).first()
    if g is None or not g.enabled:
        return None
    return max(0, g.daily_limit_micro - spent_today_micro(db, organization_id))


def model_stop(db: Session, organization_id: str) -> str | None:
    """Why the agent model may not start now (a chat turn, a loop run, replies
    to read), or None. Its tokens are booked after they are used, so the cap
    cannot hold them first: at the cap, nothing new starts until the reset."""
    if daily_left_micro(db, organization_id) != 0:
        return None
    g = get_guard(db, organization_id)
    return (f"Daily spend guard: the ${billing.from_micro(g.daily_limit_micro)} limit for today (UTC) is reached. "
            f"Raise or disable it on the dashboard, or wait for the reset at 00:00 UTC.")


def status(db: Session, organization_id: str) -> dict:
    g = get_guard(db, organization_id)
    spent = spent_today_micro(db, organization_id)
    return {
        "enabled": g.enabled,
        "daily_limit": billing.from_micro(g.daily_limit_micro),
        "spent_today": billing.from_micro(spent),
        "remaining_today": billing.from_micro(max(0, g.daily_limit_micro - spent)) if g.enabled else None,
        "resets_at": (day_start() + timedelta(days=1)).isoformat(),
        "timezone": "UTC",
        "per_run_limit": billing.from_micro(g.per_run_limit_micro) if g.per_run_limit_micro else None,
    }


CONTROLS = {"budget_exceeded": "daily_spend_guard", "cost_limit_exceeded": "per_run_limit",
            "account_under_review": "shortfall_freeze"}


def shortfall_micro(db: Session, organization_id: str) -> int:
    """Provider cost above what was charged, summed over the workspace's runs
    (runs that charged at least their cost count zero, never negative)."""
    gap = ApiRun.provider_cost_micro - func.coalesce(ApiRun.charged_micro, 0)
    total = db.query(func.coalesce(func.sum(gap), 0)).filter(
        ApiRun.organization_id == organization_id, ApiRun.provider_cost_micro.isnot(None), gap > 0).scalar()
    return int(total or 0)


def _alert_freeze(organization_id: str, shortfall: int) -> None:
    import logging
    from . import emailer
    from .errors import ApiError
    from .success import _operator_emails
    text = (f"Workspace {organization_id} is frozen: provider cost is ${billing.from_micro(shortfall)} above "
            f"what it was charged. Its runs answer account_under_review until cleared:\n"
            f"python -m app.ops.shortfall clear {organization_id}")
    for to in sorted(_operator_emails()):
        try:
            emailer.send_operator_notice(to, f"Account frozen for review: {organization_id}", text)
        except ApiError as e:
            logging.getLogger(__name__).warning("freeze notice not emailed to %s: %s", to, e.code)


def check_shortfall(db: Session, organization_id: str) -> None:
    """Freeze a workspace whose provider cost ran past its charges by the
    threshold (net of what an operator cleared): every run is refused with
    account_under_review until app.ops.shortfall clears it."""
    from .config import get_settings
    if billing.unlimited(organization_id):
        return
    limit = get_settings().shortfall_freeze_micro
    if not limit:
        return
    g = db.query(SpendGuard).filter_by(organization_id=organization_id).first()
    over = shortfall_micro(db, organization_id) - ((g.shortfall_cleared_micro or 0) if g else 0)
    if over <= limit and not (g and g.shortfall_frozen_at):
        return
    if g is None:
        g = get_guard(db, organization_id)
    if g.shortfall_frozen_at is None:
        g.shortfall_frozen_at = datetime.now(timezone.utc)
        db.commit()
        try:
            _alert_freeze(organization_id, over)
        except Exception:
            pass
    raise err("account_under_review",
              "This workspace is paused for a billing review. Contact hello@routergrowth.com to restore access.",
              {"control": "shortfall_freeze"})


def check(db: Session, organization_id: str, quoted_micro: int) -> None:
    """Raise account_under_review on a frozen workspace, cost_limit_exceeded
    when the hold exceeds an enabled per-run ceiling, budget_exceeded when it
    would breach an enabled daily cap."""
    check_shortfall(db, organization_id)
    if quoted_micro <= 0:
        return
    g = db.query(SpendGuard).filter_by(organization_id=organization_id).first()
    if g is None:
        return
    if g.per_run_limit_micro and quoted_micro > g.per_run_limit_micro:
        raise err("cost_limit_exceeded",
                  f"Per-run limit: this run would hold ${billing.from_micro(quoted_micro)}, above the "
                  f"${billing.from_micro(g.per_run_limit_micro)} ceiling on this workspace. Lower the call "
                  f"(smaller limits, max_cost) or raise the ceiling at /v1/spend-guard.",
                  {"control": "per_run_limit", "per_run_limit": billing.from_micro(g.per_run_limit_micro),
                   "hold": billing.from_micro(quoted_micro)})
    if not g.enabled:
        return
    spent = spent_today_micro(db, organization_id)
    if spent + quoted_micro > g.daily_limit_micro:
        raise err("budget_exceeded",
                  f"Daily spend guard: ${billing.from_micro(spent)} used of ${billing.from_micro(g.daily_limit_micro)} "
                  f"today (UTC); this run needs ${billing.from_micro(quoted_micro)}. Raise or disable the guard "
                  f"at /v1/spend-guard or wait for the reset.",
                  {"control": "daily_spend_guard", "spent_today": billing.from_micro(spent),
                   "daily_limit": billing.from_micro(g.daily_limit_micro),
                   "quoted": billing.from_micro(quoted_micro), "resets_at": (day_start() + timedelta(days=1)).isoformat()})
