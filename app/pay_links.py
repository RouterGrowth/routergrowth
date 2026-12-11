"""Pay links: what an agent hands its user when the wallet runs short."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import billing
from .config import get_settings
from .errors import ApiError, err

TTL_SECONDS = 7 * 86_400
PACKS = (20, 50, 100, 250, 500, 1000)


def _sig(body: str) -> str:
    key = hmac.new(get_settings().api_key_hash_secret.encode(), b"pay-link", hashlib.sha256).digest()
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()[:32]


def token(organization_id: str, kind: str, value: str, now: float | None = None) -> str:
    body = f"{organization_id}:{kind}:{value}:{int((now or time.time()) + TTL_SECONDS)}"
    return base64.urlsafe_b64encode(body.encode()).decode().rstrip("=") + "." + _sig(body)


def read(tok: str, now: float | None = None) -> dict | None:
    """The link's {organization_id, kind, value}, or None when forged, malformed or expired."""
    try:
        raw, sig = tok.rsplit(".", 1)
        body = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        org, kind, value, exp = body.split(":")
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(sig, _sig(body)) or int(exp) < (now or time.time()):
        return None
    if kind not in ("topup", "plan"):
        return None
    return {"organization_id": org, "kind": kind, "value": value}


def url(organization_id: str, kind: str, value: str) -> str:
    return f"{get_settings().public_api_url.rstrip('/')}/v1/pay/{token(organization_id, kind, value)}"


def pack_for(required_micro: int) -> int:
    """The smallest suggested top-up, in dollars, that covers what the call needed."""
    need = required_micro / 1_000_000
    return next((p for p in PACKS if p >= need), PACKS[-1])


def _month_usage_micro(db: Session, organization_id: str) -> int:
    from .models import ApiRun
    since = datetime.now(timezone.utc) - timedelta(days=30)
    return int(db.query(func.coalesce(func.sum(ApiRun.charged_micro), 0)).filter(
        ApiRun.organization_id == organization_id, ApiRun.created_at >= since).scalar() or 0)


def suggested_plan(db: Session, org):
    """The plan to offer a workspace on pay per call: the cheapest one for its last 30 days of
    usage, the smallest when no plan beats pay per call yet. None when a plan is in effect or billed,
    the workspace has a custom rate, or a partner provisioned it."""
    from . import plans, pricing
    if org.markup_bps or getattr(org, "provisioned_by_org_id", None) or plans.current(org) \
            or plans._live_subscription(db, org.id):
        return None
    usage = _month_usage_micro(db, org.id)

    def cost(p):
        return max(p.monthly_cents * 10_000, usage * p.markup_bps // pricing.PAYG_MARKUP_BPS)
    offered = sorted(plans.PLANS.values(), key=lambda p: p.monthly_cents)
    if not offered:
        return None
    best = min(offered, key=lambda p: (cost(p), p.monthly_cents))
    return best if cost(best) <= usage else offered[0]


def offer(db: Session, organization_id: str, required_micro: int) -> dict:
    """The links an insufficient_balance refusal carries, as error details. Empty for a
    workspace a partner provisioned: its customers pay the partner, not us."""
    from . import pricing
    from .models import Organization
    org = db.get(Organization, organization_id)
    if org is None or org.provisioned_by_org_id or billing.unlimited(org.id):
        return {}
    amount = pack_for(required_micro)
    out = {"add_funds": {"amount": f"{amount}.00", "url": url(org.id, "topup", str(amount))}}
    plan = suggested_plan(db, org)
    if plan is not None:
        off = int((1 - plan.markup_bps / pricing.PAYG_MARKUP_BPS) * 100 + 0.5)
        out["start_plan"] = {"plan": plan.key, "name": plan.name, "price_monthly": f"{plan.monthly_cents / 100:.2f}",
                             "note": f"${plan.monthly_cents // 100} a month, added to the balance each month; "
                                     f"every call {off}% cheaper",
                             "url": url(org.id, "plan", plan.key)}
    return out


def refusal(db: Session, organization_id: str, message: str, required_micro: int, details: dict | None = None,
            *, lower_max_cost: bool = False) -> ApiError:
    """insufficient_balance with the pay links in its details and spelled out in its message,
    so a client that shows only the message still has something its user can click. Without
    links (a partner's workspace) the message keeps the sentence app/whitelabel.py rewrites."""
    links = offer(db, organization_id, required_micro)
    if not links:
        tail = (" Lower max_cost or top up at /v1/wallet/topups/checkout." if lower_max_cost
                else " Top up at /v1/wallet/topups/checkout.")
        return err("insufficient_balance", message + tail, details)
    funds = links["add_funds"]
    text = message + (" Lower max_cost, or add $" if lower_max_cost else " Add $") + \
        f"{funds['amount'][:-3]} by card: {funds['url']}"
    if "start_plan" in links:
        p = links["start_plan"]
        text += f" Or start {p['name']} ({p['note']}): {p['url']}"
    text += " (each link opens a secure checkout, no sign-in needed)."
    return err("insufficient_balance", text, {**(details or {}), **links})
