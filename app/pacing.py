"""Send pacing: the gap and ceilings a connected account keeps, whatever the agent does."""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from .errors import err
from .models import ApiRun, OrganizationResource

COUNTED = ("created", "queued", "reserved", "running", "succeeded")

RULES: dict[str, dict] = {
    "linkedin.invite": {"kind": "linkedin_account", "gap_seconds": 60, "per_day": (20, 30, 30), "per_week": 180},
    "linkedin.message": {"kind": "linkedin_account", "gap_seconds": 15, "per_day": (40, 80, 150), "per_week": None},
    "instagram.message": {"kind": "instagram_account", "gap_seconds": 30, "per_day": (20, 50, 100), "per_week": None},
    "linkedin.comment": {"kind": "linkedin_account", "gap_seconds": 120, "per_day": (10, 20, 20), "per_week": None},
    "linkedin.post": {"kind": "linkedin_account", "gap_seconds": 600, "per_day": (2, 5, 5), "per_week": None},
}
ONCE_PER_POST = {"linkedin.comment": timedelta(days=90)}
AGE_TIERS = (timedelta(days=7), timedelta(days=30))
JITTER_SECONDS = (5, 30)
OVERRIDE_KEY = "pacing"
OVERRIDE_MAX = {"linkedin.invite": 100, "linkedin.message": 150, "instagram.message": 100, "linkedin.comment": 50,
                "linkedin.post": 20}
CONTROL = "send_pacing"
MANAGE = "/docs/api/errors#send-pacing"


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _jitter() -> int:
    lo, hi = JITTER_SECONDS
    return lo + secrets.randbelow(hi - lo + 1)


def day_start(now: datetime) -> datetime:
    """00:00 UTC of the day `now` falls in: where the daily count starts."""
    return _aware(now).astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)


def _z(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def account_rows(db: Session, org_id: str, kind: str) -> list[OrganizationResource]:
    return (db.query(OrganizationResource)
            .filter(OrganizationResource.organization_id == org_id, OrganizationResource.provider == "unipile",
                    OrganizationResource.kind == kind).all())


def override(meta: dict | None, capability: str) -> int | None:
    """The daily ceiling an operator set for this one account, or None."""
    try:
        value = int(((meta or {}).get(OVERRIDE_KEY) or {}).get(capability))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def daily_cap(rule: dict, connected_at: datetime | None, now: datetime, raised: int | None = None) -> int:
    if raised:
        return raised
    fresh, young, established = rule["per_day"]
    if connected_at is None:
        return fresh
    age = now - _aware(connected_at)
    return fresh if age < AGE_TIERS[0] else young if age < AGE_TIERS[1] else established


def same_account(stored, account_id: str, rows: list[OrganizationResource]) -> bool:
    """Whether a stored run input (account_id as given: id, label or absent) names this account."""
    value = str(stored or "").strip()
    if not value:
        return len(rows) <= 1
    if value == account_id:
        return True
    return any(r.external_id == account_id and r.name.strip().lower() == value.lower() for r in rows)


def _once_per_post(db: Session, run: ApiRun, capability: str, ref: str, account_id: str,
                   rows: list[OrganizationResource], label: str, now: datetime) -> None:
    """Refuse a second top-level comment from one account under one post: the
    same account turning up twice under a post reads as a bot, to the author
    and to LinkedIn. Stored inputs hold the post as the agent gave it (a URL,
    an urn, an id), so each is reduced to the same reference first."""
    from .adapters.unipile import post_ref
    for r in (db.query(ApiRun.id, ApiRun.input, ApiRun.created_at)
              .filter(ApiRun.organization_id == run.organization_id, ApiRun.environment == "live",
                      ApiRun.capability == capability, ApiRun.status.in_(COUNTED),
                      ApiRun.created_at >= now - ONCE_PER_POST[capability], ApiRun.id != run.id)
              .order_by(ApiRun.created_at.desc()).limit(2000)):
        stored = r.input or {}
        if stored.get("comment_id") or not same_account(stored.get("account_id"), account_id, rows):
            continue
        if (post_ref(stored.get("post_url")) or post_ref(stored.get("post_id"))) == ref:
            raise err("repeat_touch",
                      f"The {label} account already commented on this post on {_aware(r.created_at).date().isoformat()}. "
                      "Nothing was sent or charged. One comment per post per account: answer a reply in that thread "
                      "with comment_id, or comment on another post.",
                      {"control": CONTROL, "account_id": account_id, "run_id": r.id, "post_id": ref})


def check(db: Session, run: ApiRun, capability: str | None, payload: dict, now: datetime | None = None) -> None:
    """Raise `paced` when this send must wait; return quietly when it may go."""
    rule = RULES.get(capability or "")
    if rule is None or (run.environment or "live") != "live":
        return
    account_id = str(payload.get("account_id") or "")
    if not account_id:
        return
    now = now or datetime.now(timezone.utc)
    rows = account_rows(db, run.organization_id, rule["kind"])
    mine = next((r for r in rows if r.external_id == account_id), None)
    window = timedelta(days=7) if rule.get("per_week") else timedelta(days=1)
    recent = [r for r in (db.query(ApiRun.id, ApiRun.input, ApiRun.created_at, ApiRun.status)
                          .filter(ApiRun.organization_id == run.organization_id, ApiRun.environment == "live",
                                  ApiRun.capability == capability, ApiRun.status.in_(COUNTED),
                                  ApiRun.created_at >= now - window, ApiRun.id != run.id)
                          .order_by(ApiRun.created_at.desc()).limit(2000))
              if same_account((r.input or {}).get("account_id"), account_id, rows)]
    label = mine.name if mine else account_id
    what = {"invite": "invitations", "message": "messages", "comment": "comments", "post": "posts"}[capability.split(".", 1)[1]]
    if capability in ONCE_PER_POST and payload.get("post_ref") and not payload.get("comment_id"):
        _once_per_post(db, run, capability, payload["post_ref"], account_id, rows, label, now)
    if recent:
        last = _aware(recent[0].created_at)
        gap = rule["gap_seconds"] - (now - last).total_seconds()
        if gap > 0:
            wait = int(gap) + _jitter()
            raise err("paced",
                      f"The {label} account sent one of these {int((now - last).total_seconds())} s ago; sends from one "
                      f"account are at least {rule['gap_seconds']} s apart, never a burst. Nothing was sent or charged. "
                      f"Wait {wait} s, then send the next one.",
                      {"control": CONTROL, "account_id": account_id, "retry_after": wait,
                       "gap_seconds": rule["gap_seconds"], "run_id": recent[0].id})
    resets = day_start(now) + timedelta(days=1)
    today = sum(1 for r in recent if _aware(r.created_at) >= day_start(now))
    raised = override(mine.meta if mine else None, capability)
    cap = daily_cap(rule, mine.created_at if mine else None, now, raised)
    if today >= cap:
        wait = max(60, int((resets - now).total_seconds())) + _jitter()
        age = "" if mine is None or raised or cap >= max(rule["per_day"]) else \
            f" The cap rises as the account ages (connected {_aware(mine.created_at).date().isoformat()})."
        raise err("paced",
                  f"The {label} account already sent {today} {what} today, its cap of {cap} a day on RouterGrowth."
                  f"{age} Nothing was sent or charged. The day starts again at 00:00 UTC, in about "
                  f"{max(1, round(wait / 3600))} h, with the full {cap}; until then, send from another connected "
                  f"account or stop.",
                  {"control": CONTROL, "account_id": account_id, "retry_after": wait,
                   "sent_today": today, "daily_cap": cap, "resets_at": _z(resets)})
    weekly = rule.get("per_week")
    if weekly and len(recent) >= weekly:
        oldest = _aware(recent[-1].created_at)
        wait = max(60, int((oldest + timedelta(days=7) - now).total_seconds())) + _jitter()
        raise err("paced",
                  f"The {label} account sent {len(recent)} {what} in the last 7 days, its cap of {weekly} a week on "
                  f"RouterGrowth. Nothing was sent or charged. The oldest leaves the window in {wait // 3600} h.",
                  {"control": CONTROL, "account_id": account_id, "retry_after": wait,
                   "sent_this_week": len(recent), "weekly_cap": weekly})


def status(db: Session, org_id: str, capability: str, account_id: str, now: datetime | None = None) -> dict:
    """What the account may still send now, for the agent's own planning."""
    rule = RULES.get(capability)
    if rule is None:
        return {}
    now = now or datetime.now(timezone.utc)
    rows = account_rows(db, org_id, rule["kind"])
    mine = next((r for r in rows if r.external_id == account_id), None)
    window = timedelta(days=7) if rule.get("per_week") else timedelta(days=1)
    recent = [r for r in (db.query(ApiRun.id, ApiRun.input, ApiRun.created_at)
                          .filter(ApiRun.organization_id == org_id, ApiRun.environment == "live",
                                  ApiRun.capability == capability, ApiRun.status.in_(COUNTED),
                                  ApiRun.created_at >= now - window).order_by(ApiRun.created_at.desc()).limit(2000))
              if same_account((r.input or {}).get("account_id"), account_id, rows)]
    today = sum(1 for r in recent if _aware(r.created_at) >= day_start(now))
    cap = daily_cap(rule, mine.created_at if mine else None, now, override(mine.meta if mine else None, capability))
    out = {"gap_seconds": rule["gap_seconds"], "sent_today": today, "daily_cap": cap,
           "remaining_today": max(0, cap - today), "resets_at": _z(day_start(now) + timedelta(days=1))}
    if rule.get("per_week"):
        out.update({"sent_this_week": len(recent), "weekly_cap": rule["per_week"],
                    "remaining_this_week": max(0, rule["per_week"] - len(recent))})
    return out
