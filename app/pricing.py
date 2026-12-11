"""One reference markup, one rate per workspace."""

import re
from datetime import datetime, timedelta, timezone

MARKUP = 1.0
MARKUP_BPS = 10_000
PAYG_MARKUP_BPS = 10_000
SHOWN_MARKUP_BPS = 10_000
FLOOR_MICRO = 0


def price(cost_usd: float, *, floor_micro: int = FLOOR_MICRO) -> int:
    """A flat or base price in micro-USD for a call that costs cost_usd."""
    return max(floor_micro, round(cost_usd * MARKUP * 1_000_000))


def per_result(cost_usd: float) -> int:
    """A per-result increment in micro-USD; the base carries the floor."""
    return round(cost_usd * MARKUP * 1_000_000)


MIN_MARKUP_BPS = 10_000


def trial_until(db, org) -> datetime | None:
    """When a new workspace's trial rate ends: config.trial_rate_days after
    sign-up, or at once on its first payment (a top-up or a plan fee). Until
    then it settles at SHOWN_MARKUP_BPS, the rate the public prices show.
    None for a workspace past it, one that paid, or one on a partner rate
    (its own markup_bps, or provisioned by a partner)."""
    from .config import get_settings
    from .models import WalletAccount, WalletLedgerEntry
    days = get_settings().trial_rate_days
    if days <= 0 or org.markup_bps or org.provisioned_by_org_id or org.created_at is None:
        return None
    created = org.created_at if org.created_at.tzinfo else org.created_at.replace(tzinfo=timezone.utc)
    until = created + timedelta(days=days)
    if until <= datetime.now(timezone.utc):
        return None
    paid = (db.query(WalletLedgerEntry.id)
            .join(WalletAccount, WalletAccount.id == WalletLedgerEntry.wallet_id)
            .filter(WalletAccount.organization_id == org.id,
                    WalletLedgerEntry.type.in_(("topup", "plan_credit")))
            .first())
    return None if paid else until


def workspace_markup_bps(db, organization_id: str) -> int:
    """The markup this workspace settles at: the lower of its partner rate
    (else pay per call), the monthly plan it has paid for (app/plans.py) and,
    for a new workspace that has not paid yet, the trial rate (trial_until)."""
    from . import billing
    from .models import Organization
    if billing.unlimited(organization_id):
        return SHOWN_MARKUP_BPS
    org = db.get(Organization, organization_id)
    if org is None:
        return PAYG_MARKUP_BPS
    if trial_until(db, org) is not None:
        return SHOWN_MARKUP_BPS
    bps = int(getattr(org, "markup_bps", None) or PAYG_MARKUP_BPS)
    plan_bps, until = getattr(org, "plan_markup_bps", None), getattr(org, "plan_until", None)
    if plan_bps and until is not None:
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        if until > datetime.now(timezone.utc):
            bps = min(bps, int(plan_bps))
    return bps


def to_list_micro(workspace_micro: int | None, markup_bps: int) -> int | None:
    """An amount the workspace stated in its own terms (a max_cost), in list
    terms, rounded up: the catalog and the router price in list terms."""
    if workspace_micro is None or markup_bps == MARKUP_BPS:
        return workspace_micro
    return -(-workspace_micro * MARKUP_BPS // max(markup_bps, MIN_MARKUP_BPS))


def at_workspace_markup(list_charge_micro: int, markup_bps: int) -> int:
    """A list-price settlement rescaled to the workspace's markup."""
    if markup_bps == MARKUP_BPS or list_charge_micro <= 0:
        return list_charge_micro
    return max(0, list_charge_micro * max(markup_bps, MIN_MARKUP_BPS) // MARKUP_BPS)


def cost_at_markup(cost_micro: int, markup_bps: int = MARKUP_BPS) -> int:
    """A provider cost in micro-USD at a markup: what the customer pays for it.
    Raw rate-card estimates are provider costs, so they go through this, never
    at_workspace_markup (which rescales an amount already at list)."""
    return cost_micro * max(markup_bps, MIN_MARKUP_BPS) // 10_000


_NOTE_PRICE = re.compile(r"(?<!\+ )\$(\d+(?:\.\d+)?)(?!\d|\.\d| upstream)")


def note_at_markup(note: str, markup_bps: int) -> str:
    """A catalog billing note at a workspace's rate."""
    if not note or markup_bps == MARKUP_BPS:
        return note

    def sub(m: re.Match) -> str:
        micro = at_workspace_markup(round(float(m.group(1)) * 1_000_000), markup_bps)
        whole, frac = f"{micro / 1_000_000:.6f}".rstrip("0").split(".")
        return f"${whole}.{frac.ljust(2, '0')}"
    return _NOTE_PRICE.sub(sub, note)


def schema_at_markup(schema: dict, markup_bps: int) -> dict:
    """Priced by the catalog."""
    if markup_bps == MARKUP_BPS:
        return schema

    def walk(node):
        if isinstance(node, dict):
            return {k: note_at_markup(v, markup_bps) if k == "description" and isinstance(v, str) else walk(v)
                    for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    return walk(schema)


def shown(list_micro: int) -> int:
    """A reference price as the public sees it: at the lowest plan rate. A
    signed-in workspace is quoted at its own rate instead."""
    return at_workspace_markup(list_micro, SHOWN_MARKUP_BPS)


def usd(micro: int) -> str:
    return f"${micro / 1_000_000:.4f}".rstrip("0").rstrip(".")
