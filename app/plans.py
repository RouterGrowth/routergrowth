"""Monthly plans: a subscription that lowers RouterGrowth's margin on every call."""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import billing, pricing, stripe_gateway as gateway
from .config import get_settings
from .errors import err
from .models import Organization, PlanPeriod, PlanSubscription, StripeCustomer, WalletLedgerEntry, utcnow

log = logging.getLogger("plans")

GRACE = timedelta(days=3)
LIVE = ("active", "trialing", "past_due")
PORTAL_TAG = "billing_v1"
CREDIT = "plan_credit"
CREDIT_REVERSAL = "plan_credit_reversal"
CREDIT_EXPIRY = "plan_credit_expiry"
SPEND = ("usage_charge", "subscription_charge", "model_charge")


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    monthly_cents: int
    margin_discount_pct: int

    @property
    def markup_bps(self) -> int:
        """Provider cost plus the pay-per-call margin less the plan's share of it."""
        margin = pricing.PAYG_MARKUP_BPS - 10_000
        return 10_000 + margin * (100 - self.margin_discount_pct) // 100

    @property
    def lookup_key(self) -> str:
        return f"rg_plan_{self.key}_monthly_{self.monthly_cents}"


PLANS: dict[str, Plan] = {}


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _ts(value) -> datetime | None:
    return datetime.fromtimestamp(int(value), tz=timezone.utc) if value else None


def _id(value) -> str | None:
    """A Stripe reference that may arrive as an id or an expanded object."""
    if isinstance(value, dict):
        return value.get("id")
    return value or None



def refresh(db: Session, organization_id: str) -> Organization | None:
    """Recompute the plan in effect from the paid periods and write it onto
    the organization. Run after every change to a period or a subscription."""
    org = db.get(Organization, organization_id)
    if org is None:
        return None
    now = utcnow()
    subs = {s.stripe_subscription_id: s for s in
            db.query(PlanSubscription).filter_by(organization_id=organization_id)}
    periods = (db.query(PlanPeriod)
               .filter(PlanPeriod.organization_id == organization_id, PlanPeriod.revoked_at.is_(None),
                       PlanPeriod.ends_at > now - GRACE).all())
    newest: dict = {}
    for p in periods:
        seen = newest.get(p.stripe_subscription_id)
        if seen is None or _aware(p.ends_at) > _aware(seen.ends_at):
            newest[p.stripe_subscription_id] = p
    best = None
    for p in periods:
        until = _aware(p.ends_at)
        sub = subs.get(p.stripe_subscription_id)
        if newest.get(p.stripe_subscription_id) is p and sub is not None \
                and sub.status in LIVE and not sub.cancel_at_period_end:
            until += GRACE
        if not (_aware(p.starts_at) <= now + timedelta(minutes=5) and now < until):
            continue
        if best is None or p.markup_bps < best[0] or (p.markup_bps == best[0] and until > best[1]):
            best = (p.markup_bps, until, p.plan)
    if best is None:
        org.plan = org.plan_markup_bps = org.plan_until = None
    else:
        org.plan_markup_bps, org.plan_until, org.plan = best
    db.commit()
    return org


def current(org: Organization) -> Plan | None:
    until = _aware(org.plan_until)
    if org.plan and until is not None and until > utcnow():
        return PLANS.get(org.plan)
    return None


def _live_subscription(db: Session, organization_id: str) -> PlanSubscription | None:
    return (db.query(PlanSubscription)
            .filter(PlanSubscription.organization_id == organization_id, PlanSubscription.status.in_(LIVE))
            .order_by(PlanSubscription.created_at.desc()).first())


def _plan_payload(p: Plan) -> dict:
    return {"key": p.key, "name": p.name, "price_monthly": f"{p.monthly_cents / 100:.2f}",
            "margin_discount_pct": p.margin_discount_pct,
            "calls_off_pct": round((1 - p.markup_bps / pricing.PAYG_MARKUP_BPS) * 100, 2)}


def overview(db: Session, org: Organization) -> dict:
    """What GET /v1/plan answers: the plan in effect (null: pay per call),
    the subscription behind it and the plans on offer. Never a rate."""
    plan = current(org)
    sub = _live_subscription(db, org.id)
    return {
        "plan": dict(_plan_payload(plan), until=_aware(org.plan_until).isoformat()) if plan else None,
        "subscription": {
            "plan": sub.plan,
            "status": sub.status,
            "cancel_at_period_end": sub.cancel_at_period_end,
            "current_period_end": sub.current_period_end and _aware(sub.current_period_end).isoformat(),
        } if sub else None,
        "custom_rate": bool(org.markup_bps),
        "plans": [_plan_payload(p) for p in PLANS.values()],
    }



_price_ids: dict[str, str] = {}
_price_plans: dict[str, str | None] = {}


def price_id(plan: Plan) -> str:
    """The plan's monthly Stripe price, created on first use."""
    if plan.key in _price_ids:
        return _price_ids[plan.key]
    stripe = gateway._stripe()

    def find():
        found = gateway._plain(stripe.Price.list(lookup_keys=[plan.lookup_key], active=True, limit=1))
        return (found.get("data") or [None])[0]

    price = find()
    if price is None:
        product = stripe.Product.create(name=f"RouterGrowth {plan.name}", metadata={"plan": plan.key},
                                        tax_code="txcd_10103001")
        try:
            price = stripe.Price.create(product=product["id"], currency="usd", unit_amount=plan.monthly_cents,
                                        recurring={"interval": "month"}, tax_behavior="exclusive",
                                        lookup_key=plan.lookup_key, metadata={"plan": plan.key})
        except stripe.StripeError:
            price = find()
            if price is None:
                raise
    _price_ids[plan.key] = price["id"]
    _price_plans[price["id"]] = plan.key
    return price["id"]


def _key_of(price: dict) -> str | None:
    key = (price.get("metadata") or {}).get("plan")
    if key in PLANS:
        return key
    return next((p.key for p in PLANS.values() if price.get("lookup_key") == p.lookup_key), None)


def plan_of_price(price) -> Plan | None:
    """The plan a Stripe price bills, from the metadata or lookup key we set.
    Subscription items carry the price object, invoice lines only its id."""
    if not price:
        return None
    if isinstance(price, dict):
        key = _key_of(price)
        if price.get("id"):
            _price_plans[price["id"]] = key
        return PLANS.get(key or "")
    if price not in _price_plans:
        _price_plans[price] = _key_of(gateway._plain(gateway._stripe().Price.retrieve(price)))
    return PLANS.get(_price_plans[price] or "")



def _organization_for(db: Session, customer) -> str | None:
    row = db.query(StripeCustomer).filter_by(stripe_customer_id=_id(customer)).first() if customer else None
    return row.organization_id if row else None


def subscription_of_invoice(invoice: dict) -> str | None:
    details = (invoice.get("parent") or {}).get("subscription_details") or {}
    return _id(details.get("subscription")) or _id(invoice.get("subscription"))


def _line_price(line: dict):
    details = (line.get("pricing") or {}).get("price_details") or {}
    return details.get("price") or line.get("price")


def record_paid_invoice(db: Session, invoice: dict) -> str:
    """A paid plan invoice opens a plan period with the plan and dates of its
    positive plan line: a renewal has one; an upgrade's prorated invoice
    credits the old plan (negative) and charges the new one."""
    sub_id = subscription_of_invoice(invoice)
    if not sub_id:
        return "ignored"
    if db.query(PlanPeriod).filter_by(stripe_invoice_id=invoice["id"]).first():
        return "duplicate"
    best = None
    for line in (invoice.get("lines") or {}).get("data") or []:
        if int(line.get("amount") or 0) <= 0:
            continue
        plan = plan_of_price(_line_price(line))
        if plan is not None and (best is None or plan.markup_bps < best[0].markup_bps):
            best = (plan, line)
    if best is None:
        return "ignored"
    org_id = _organization_for(db, invoice.get("customer"))
    if org_id is None:
        log.error("paid plan invoice %s for unknown customer %s", invoice["id"], invoice.get("customer"))
        return "unknown_customer"
    plan, line = best
    period = line.get("period") or {}
    start, end = _ts(period.get("start")), _ts(period.get("end"))
    if start is None or end is None or end <= start:
        log.error("plan invoice %s has no usable period: %s", invoice["id"], period)
        return "ignored"
    expire_credits(db, org_id)
    paid_cents = int(invoice.get("amount_paid") or 0)
    credit_cents = credit_cents_of(invoice)
    wallet = billing.get_or_create_wallet(db, org_id) if credit_cents > 0 else None
    db.add(PlanPeriod(organization_id=org_id, plan=plan.key, markup_bps=plan.markup_bps,
                      stripe_subscription_id=sub_id, stripe_invoice_id=invoice["id"],
                      amount_paid_cents=paid_cents, starts_at=start, ends_at=end))
    try:
        if wallet is not None:
            billing.credit(db, wallet.id, credit_cents * 10_000, CREDIT, reference=invoice["id"],
                           note=f"{plan.name} plan, {start:%b %-d} to {end:%b %-d}")
        else:
            db.commit()
    except IntegrityError:
        db.rollback()
        return "duplicate"
    refresh(db, org_id)
    return "plan_paid"


def credit_cents_of(invoice: dict) -> int:
    """What a paid plan invoice adds to the wallet: the amount collected,
    less any tax on it."""
    paid = int(invoice.get("amount_paid") or 0)
    before_tax = invoice.get("total_excluding_tax")
    return max(0, min(paid, int(before_tax)) if before_tax is not None else paid)


def sync_subscription(db: Session, sub: dict) -> str:
    """Mirror a subscription from a customer.subscription.* event or an API
    response. An ended subscription also ends its periods at once (a
    cancellation at period end ends them on time anyway)."""
    items = (sub.get("items") or {}).get("data") or []
    plan = next((p for p in (plan_of_price(i.get("price")) for i in items) if p), None)
    if plan is None and (sub.get("metadata") or {}).get("purpose") != "plan":
        return "ignored"
    org_id = _organization_for(db, sub.get("customer"))
    if org_id is None:
        log.error("plan subscription %s for unknown customer %s", sub["id"], sub.get("customer"))
        return "unknown_customer"
    row = db.query(PlanSubscription).filter_by(stripe_subscription_id=sub["id"]).first()
    if row is None:
        others = _live_subscription(db, org_id)
        if others is not None and sub.get("status") in LIVE:
            log.error("org %s now has two live plan subscriptions: %s and %s",
                      org_id, others.stripe_subscription_id, sub["id"])
        row = PlanSubscription(organization_id=org_id, stripe_subscription_id=sub["id"])
        db.add(row)
    elif row.status == "canceled" and sub.get("status") != "canceled":
        return "stale"
    row.status = sub.get("status") or "unknown"
    row.plan = plan.key if plan else None
    row.cancel_at_period_end = bool(sub.get("cancel_at_period_end") or sub.get("cancel_at"))
    ends = [i.get("current_period_end") for i in items if i.get("current_period_end")]
    row.current_period_end = _ts(max(ends) if ends else sub.get("current_period_end"))
    row.ended_at = _ts(sub.get("ended_at"))
    row.updated_at = utcnow()
    if row.status == "canceled":
        ended = row.ended_at or utcnow()
        for p in db.query(PlanPeriod).filter_by(stripe_subscription_id=sub["id"]):
            if _aware(p.ends_at) > ended:
                p.ends_at = ended
    db.commit()
    refresh(db, org_id)
    return "synced"


def plan_invoice_of_charge(db: Session, charge: dict) -> str | None:
    """The plan invoice a charge paid, or None for anything else. Older API
    versions name the invoice on the charge; since 2025 only the invoice's
    payments point back at the payment intent."""
    invoice_id = _id(charge.get("invoice"))
    if invoice_id is None and charge.get("payment_intent") and gateway.is_configured():
        found = gateway._plain(gateway._stripe().InvoicePayment.list(
            payment={"type": "payment_intent", "payment_intent": _id(charge["payment_intent"])}, limit=1))
        invoice_id = _id(((found.get("data") or [{}])[0]).get("invoice"))
    if invoice_id is None:
        return None
    if db.query(PlanPeriod).filter_by(stripe_invoice_id=invoice_id).first():
        return invoice_id
    if not gateway.is_configured():
        return None
    return invoice_id if subscription_of_invoice(gateway._plain(gateway._stripe().Invoice.retrieve(invoice_id))) else None


def revoke_invoice(db: Session, invoice_id: str, reason: str) -> str:
    rows = db.query(PlanPeriod).filter_by(stripe_invoice_id=invoice_id, revoked_at=None).all()
    for r in rows:
        r.revoked_at, r.revoked_reason = utcnow(), reason[:200]
    db.commit()
    if rows:
        _reverse_credit(db, invoice_id, reason)
    for org_id in {r.organization_id for r in rows}:
        refresh(db, org_id)
    return "plan_revoked" if rows else "ignored"


def _reverse_credit(db: Session, invoice_id: str, reason: str) -> None:
    """Take back the wallet credit a plan invoice granted, once. The balance
    may go negative: credit already spent is owed, as with a refunded top-up."""
    reference = f"plan_reversal:{invoice_id}"
    granted = db.query(WalletLedgerEntry).filter_by(type=CREDIT, reference=invoice_id).first()
    if granted is None or db.query(WalletLedgerEntry).filter_by(type=CREDIT_REVERSAL, reference=reference).first():
        return
    expired = db.query(WalletLedgerEntry).filter_by(type=CREDIT_EXPIRY, reference=_expiry_ref(invoice_id)).first()
    owed = granted.amount_micro + (expired.amount_micro if expired else 0)
    if owed > 0:
        billing.debit(db, granted.wallet_id, owed, CREDIT_REVERSAL, reference=reference,
                      note=f"Plan payment {reason[:120]}: plan credit taken back")


def _expiry_ref(invoice_id: str) -> str:
    return f"plan_expiry:{invoice_id}"


def _unused_micro(db: Session, wallet_id: str, period: PlanPeriod) -> int:
    """What is left of a period's credit at its end. Spend comes out of plan
    credit first, in the order it happened: out of the credit of the period
    running at the time, the one ending soonest first when two run together
    (an upgrade's credit runs beside its plan's, from the upgrade to the same
    end). Spend beyond the running credit came out of deposits, and never
    counts against credit paid for later."""
    lo, hi = _aware(period.starts_at), _aware(period.ends_at)
    paid = db.query(PlanPeriod).filter(PlanPeriod.organization_id == period.organization_id,
                                       PlanPeriod.revoked_at.is_(None), PlanPeriod.id != period.id).all()
    group, grew = [period], True
    while grew:
        grew = False
        for p in paid:
            if p not in group and _aware(p.starts_at) < hi and _aware(p.ends_at) > lo:
                group.append(p)
                lo, hi, grew = min(lo, _aware(p.starts_at)), max(hi, _aware(p.ends_at)), True
    by_invoice = {p.stripe_invoice_id: p for p in group}
    left = {by_invoice[e.reference].id: e.amount_micro for e in db.query(WalletLedgerEntry).filter(
        WalletLedgerEntry.type == CREDIT, WalletLedgerEntry.reference.in_(list(by_invoice)))}
    end = _aware(period.ends_at)
    marks = sorted({t for p in group for t in (_aware(p.starts_at), _aware(p.ends_at)) if t <= end})
    carry = 0
    for a, b in zip(marks, marks[1:]):
        spent = carry - int(db.query(func.coalesce(func.sum(WalletLedgerEntry.amount_micro), 0)).filter(
            WalletLedgerEntry.wallet_id == wallet_id, WalletLedgerEntry.type.in_(SPEND),
            WalletLedgerEntry.created_at >= a, WalletLedgerEntry.created_at < b).scalar())
        carry = min(0, spent)
        running = [p for p in group if _aware(p.starts_at) <= a and _aware(p.ends_at) >= b]
        for p in sorted(running, key=lambda p: (_aware(p.ends_at), _aware(p.starts_at))):
            used = max(0, min(spent, left.get(p.id, 0)))
            left[p.id] = left.get(p.id, 0) - used
            spent -= used
    return max(0, left.get(period.id, 0))


def expire_credits(db: Session, organization_id: str | None = None, now: datetime | None = None) -> list[dict]:
    """Plan credit lasts for the period it was paid for. For every ended
    period: what the wallet spent during the period counts against plan
    credit first (_unused_micro), and the rest of the period's credit is
    taken back, never below a zero balance. One ledger entry per period (zero
    when nothing was left) marks it done, written under the wallet lock, so
    sweeps running together expire a period once."""
    now = now or utcnow()
    query = db.query(PlanPeriod).filter(PlanPeriod.ends_at <= now, PlanPeriod.revoked_at.is_(None))
    if organization_id:
        query = query.filter(PlanPeriod.organization_id == organization_id)
    out = []
    for period_id, org_id, invoice_id in [(p.id, p.organization_id, p.stripe_invoice_id)
                                          for p in query.order_by(PlanPeriod.starts_at).all()]:
        reference = _expiry_ref(invoice_id)
        if db.query(WalletLedgerEntry).filter_by(type=CREDIT_EXPIRY, reference=reference).first():
            continue
        granted = db.query(WalletLedgerEntry).filter_by(type=CREDIT, reference=invoice_id).first()
        if granted is None:
            continue
        wallet = billing._locked(db, granted.wallet_id)
        period = db.query(PlanPeriod).filter_by(id=period_id).populate_existing().one()
        if period.revoked_at is not None or db.query(WalletLedgerEntry).filter_by(
                type=CREDIT_EXPIRY, reference=reference).first():
            db.commit()
            continue
        take = max(0, min(_unused_micro(db, wallet.id, period), wallet.balance_micro))
        wallet.balance_micro -= take
        db.add(WalletLedgerEntry(wallet_id=wallet.id, type=CREDIT_EXPIRY, amount_micro=-take,
                                 balance_after_micro=wallet.balance_micro, reference=reference,
                                 note=f"Unused {PLANS[period.plan].name if period.plan in PLANS else period.plan} plan credit, "
                                      f"period ended {_aware(period.ends_at):%b %-d}"))
        db.commit()
        out.append({"organization_id": org_id, "invoice": invoice_id, "expired_micro": take})
    return out


def record_refund(db: Session, invoice_id: str, charge: dict) -> str:
    """A plan payment refunded in full stops its period and takes its wallet
    credit back; a partial refund is a goodwill credit: the plan and the
    wallet credit stay."""
    total, refunded = int(charge.get("amount") or 0), int(charge.get("amount_refunded") or 0)
    if charge.get("refunded") is True or (total and refunded >= total):
        return revoke_invoice(db, invoice_id, f"refunded (charge {charge.get('id')})")
    return "plan_partial_refund"



def _checkout(db: Session, org: Organization, plan: Plan, attribution: dict | None = None,
              back: str | None = None) -> dict:
    """`back`: the page Stripe returns to (our own app's billing page); the dashboard without it."""
    settings = get_settings()
    back = back or f"{settings.public_web_url}/dashboard"
    stripe = gateway._stripe()
    customer_id = gateway.get_or_create_customer(db, org)
    try:
        opened = gateway._plain(stripe.checkout.Session.list(customer=customer_id, status="open", limit=20))
        for s in opened.get("data") or []:
            if (s.get("metadata") or {}).get("purpose") == "plan":
                stripe.checkout.Session.expire(s["id"])
    except Exception:
        log.exception("could not expire open plan checkouts for %s", customer_id)
    meta = {"purpose": "plan", "organization_id": org.id, "plan": plan.key}
    session = stripe.checkout.Session.create(
        mode="subscription",
        customer=customer_id,
        customer_update={"address": "auto", "name": "auto"},
        line_items=[{"price": price_id(plan), "quantity": 1}],
        automatic_tax={"enabled": settings.stripe_automatic_tax},
        billing_address_collection="required",
        tax_id_collection={"enabled": True},
        subscription_data={"metadata": meta},
        metadata={**meta, **gateway.checkout_attribution(org, attribution)},
        success_url=f"{back}?plan=success",
        cancel_url=f"{back}?plan=cancelled",
    )
    return {"status": "checkout", "checkout_url": session["url"], "session_id": session["id"]}


def choose(db: Session, org: Organization, plan: Plan, attribution: dict | None = None,
           back: str | None = None) -> dict:
    """Start, switch or resume the workspace's plan. An upgrade applies now
    and charges the prorated difference (the change is refused if the card
    declines); a downgrade applies from the next renewal."""
    if billing.unlimited(org.id):
        raise err("forbidden", gateway.NO_PAYMENT)
    if org.markup_bps and plan.markup_bps >= org.markup_bps:
        raise err("invalid_request", "This workspace already has a custom rate at least as low as the "
                                     f"{plan.name} plan; the plan would not lower your prices.")
    sub = _live_subscription(db, org.id)
    if sub is None:
        return _checkout(db, org, plan, attribution, back)
    stripe = gateway._stripe()
    live = gateway._plain(stripe.Subscription.retrieve(sub.stripe_subscription_id))
    items = (live.get("items") or {}).get("data") or []
    if not items:
        raise err("conflict", "The subscription has no plan item; contact support.")
    now_plan = next((p for p in (plan_of_price(i.get("price")) for i in items) if p), None)
    meta = {"purpose": "plan", "organization_id": org.id, "plan": plan.key}
    paid, reverted = current(org), False
    if paid is not None and now_plan is not None and paid.markup_bps < now_plan.markup_bps:
        live = gateway._plain(stripe.Subscription.modify(
            live["id"], items=[{"id": items[0]["id"], "price": price_id(paid)}], proration_behavior="none",
            metadata=dict(meta, plan=paid.key)))
        items = (live.get("items") or {}).get("data") or items
        now_plan, reverted = paid, True
    if now_plan is not None and now_plan.key == plan.key:
        if live.get("cancel_at_period_end") or live.get("cancel_at"):
            live = gateway._plain(stripe.Subscription.modify(live["id"], cancel_at_period_end=False, metadata=meta))
        elif not reverted:
            return {"status": "unchanged", **overview(db, org)}
        sync_subscription(db, live)
        return {"status": "resumed", **overview(db, org)}
    upgrade = now_plan is None or plan.markup_bps < now_plan.markup_bps
    try:
        updated = gateway._plain(stripe.Subscription.modify(
            live["id"],
            items=[{"id": items[0]["id"], "price": price_id(plan)}],
            proration_behavior="always_invoice" if upgrade else "none",
            payment_behavior="error_if_incomplete",
            cancel_at_period_end=False,
            metadata=meta,
            expand=["latest_invoice"],
        ))
    except stripe.CardError as exc:
        raise err("invalid_request", f"The card was declined, so the plan did not change: "
                                     f"{exc.user_message or 'try another card in Manage billing'}.")
    latest = updated.get("latest_invoice")
    updated["latest_invoice"] = _id(latest)
    sync_subscription(db, updated)
    if upgrade and isinstance(latest, dict) and latest.get("status") == "paid":
        record_paid_invoice(db, latest)
    return {"status": "upgraded" if upgrade else "scheduled", **overview(db, org)}


def cancel(db: Session, org: Organization) -> dict:
    """Stop renewing: the plan runs to the end of the period already paid."""
    sub = _live_subscription(db, org.id)
    if sub is None:
        raise err("invalid_request", "There is no plan to cancel; this workspace pays per call.")
    sync_subscription(db, gateway._plain(gateway._stripe().Subscription.modify(
        sub.stripe_subscription_id, cancel_at_period_end=True)))
    return {"status": "cancelling", **overview(db, org)}


_portal_config: str | None = None


def _portal_configuration() -> str:
    """Card, billing details and invoices. Plan changes stay on choose() and
    cancel(), which keep the proration rules in the module docstring."""
    global _portal_config
    if _portal_config:
        return _portal_config
    stripe = gateway._stripe()
    for c in gateway._plain(stripe.billing_portal.Configuration.list(active=True, limit=100)).get("data") or []:
        if (c.get("metadata") or {}).get("routergrowth") == PORTAL_TAG:
            _portal_config = c["id"]
            return _portal_config
    _portal_config = stripe.billing_portal.Configuration.create(
        business_profile={"headline": "RouterGrowth billing"},
        features={
            "invoice_history": {"enabled": True},
            "payment_method_update": {"enabled": True},
            "customer_update": {"enabled": True, "allowed_updates": ["name", "email", "address", "tax_id"]},
            "subscription_cancel": {"enabled": False},
            "subscription_update": {"enabled": False},
        },
        metadata={"routergrowth": PORTAL_TAG},
    )["id"]
    return _portal_config


def portal_url(db: Session, org: Organization, back: str | None = None) -> str:
    session = gateway._stripe().billing_portal.Session.create(
        customer=gateway.get_or_create_customer(db, org),
        configuration=_portal_configuration(),
        return_url=back or f"{get_settings().public_web_url}/dashboard#/billing",
    )
    return session["url"]



def simulate(db: Session, org: Organization, plan: Plan | None) -> dict:
    """Test environments without Stripe: a 30-day period with no payment,
    replacing any earlier simulated one; plan None ends it."""
    for p in db.query(PlanPeriod).filter(PlanPeriod.organization_id == org.id,
                                         PlanPeriod.stripe_invoice_id.like("sim_%"),
                                         PlanPeriod.revoked_at.is_(None)):
        p.revoked_at, p.revoked_reason = utcnow(), "replaced by a simulated change"
    if plan is not None:
        now = utcnow()
        db.add(PlanPeriod(organization_id=org.id, plan=plan.key, markup_bps=plan.markup_bps,
                          stripe_invoice_id=f"sim_{uuid.uuid4().hex}", amount_paid_cents=0,
                          starts_at=now, ends_at=now + timedelta(days=30)))
    db.commit()
    refresh(db, org.id)
    return {"status": "simulated", "mode": "test_simulation",
            "note": "No payment collected: Stripe is not configured here.", **overview(db, org)}
