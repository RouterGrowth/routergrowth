"""Who may use RouterGrowth's own chat (app.routergrowth.com)."""

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from . import billing, guards, plans
from .config import get_settings
from .models import OAuthToken, Organization, utcnow
from .security import first_party_clients

TRIAL = timedelta(days=7)


def plan_required(organization_id: str) -> bool:
    raw = get_settings().chat_requires_plan.strip()
    if raw == "all":
        return True
    return organization_id in {o.strip() for o in raw.split(",") if o.strip()}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def first_sign_in(db: Session, organization_id: str) -> datetime | None:
    """The first token our own apps were issued for this workspace. Tokens are
    revoked, never deleted, so this stays put across refreshes and sign-outs."""
    first = (db.query(OAuthToken.created_at)
             .filter(OAuthToken.organization_id == organization_id,
                     OAuthToken.client_id.in_(first_party_clients()))
             .order_by(OAuthToken.created_at).limit(1).scalar())
    return _aware(first) if first else None


def access(db: Session, org: Organization) -> dict:
    """May this workspace start a chat turn now, and if not, why."""
    now = utcnow()
    unlimited = billing.unlimited(org.id)
    plan = plans.current(org)
    trial_ends = (first_sign_in(db, org.id) or now) + TRIAL
    required = plan_required(org.id)
    covered = unlimited or plan is not None or not required or now < trial_ends
    available = billing.available_micro(billing.get_or_create_wallet(db, org.id))
    funded = unlimited or available > 0
    reason = None if covered and funded else ("subscription_required" if not covered else "payment_required")
    if reason is None and guards.model_stop(db, org.id):
        reason = "daily_limit"
    return {"allowed": reason is None, "reason": reason, "plan": plan.name if plan else None,
            "plan_required": required,
            "trial_ends_at": None if (unlimited or plan) else trial_ends.isoformat(),
            "available_micro": available, "unlimited": unlimited}
