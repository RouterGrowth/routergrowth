"""Stripe integration: wallet top-ups via Checkout, auto top-up via Invoicing,
Stripe Tax on both, crediting only from verified webhooks (brief §9). Monthly
plan subscriptions live in app/plans.py; their invoices never credit the wallet."""

import re
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from . import billing, referrals
from .config import get_settings
from .errors import err
from .models import (AutoTopupSetting, Organization, OrganizationMembership, StripeCustomer,
                     User, WalletLedgerEntry, X402Payment)

log = logging.getLogger("stripe_gateway")

NO_PAYMENT = "This workspace is unlimited: it has no wallet to pay into, so nothing was charged."

AUTO_TOPUP_COOLDOWN = timedelta(minutes=10)
AUTO_TOPUP_FAILURE_BACKOFF = timedelta(hours=24)


def _stripe():
    import stripe
    stripe.api_key = get_settings().stripe_secret_key
    return stripe


def is_configured() -> bool:
    return bool(get_settings().stripe_secret_key)


def _plain(stripe_obj) -> dict:
    """StripeObject → plain nested dict. The SDK dropped dict methods (.get)
    from resources in v15, and to_dict_recursive with it; the JSON round-trip
    is the conversion that survives SDK upgrades."""
    if isinstance(stripe_obj, dict):
        return stripe_obj
    return json.loads(str(stripe_obj))


def _cents(amount_micro: int) -> int:
    if amount_micro % 10_000:
        raise err("invalid_request", "Top-up amounts must be whole cents.")
    return amount_micro // 10_000


def _owner_email(db: Session, organization_id: str) -> str | None:
    row = (db.query(User.email).join(OrganizationMembership, OrganizationMembership.user_id == User.id)
           .filter(OrganizationMembership.organization_id == organization_id)
           .order_by(OrganizationMembership.created_at).first())
    return row[0] if row else None


def get_or_create_customer(db: Session, organization: Organization) -> str:
    row = db.query(StripeCustomer).filter_by(organization_id=organization.id).first()
    if row:
        return row.stripe_customer_id
    customer = _stripe().Customer.create(
        name=organization.name,
        email=_owner_email(db, organization.id),
        metadata={"organization_id": organization.id},
    )
    db.add(StripeCustomer(organization_id=organization.id, stripe_customer_id=customer["id"]))
    db.commit()
    return customer["id"]


_DATAFAST_KEYS = ("datafast_visitor_id", "datafast_session_id")
_DATAFAST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def attribution_meta(*sources) -> dict:
    """DataFast's visitor and session ids, from the first source that carries
    each (request body, then cookies). DataFast reads them off the Checkout
    Session's metadata to attribute the payment to a marketing channel."""
    meta = {}
    for key in _DATAFAST_KEYS:
        for source in sources:
            value = (source or {}).get(key)
            if isinstance(value, str) and _DATAFAST_ID.fullmatch(value):
                meta[key] = value
                break
    return meta


def checkout_attribution(organization: Organization, attribution: dict | None) -> dict:
    """The metadata a checkout carries for DataFast: the ids sent with the request, and when it had none (a
    checkout opened in the app, which loads no DataFast, or an agent's pay link) the visitor id kept at signup
    in the workspace's first touch. The signup's session id is not reused: that session is over."""
    out = dict(attribution or {})
    if "datafast_visitor_id" not in out:
        out.update(attribution_meta({"datafast_visitor_id": (organization.first_touch or {}).get("datafast_visitor_id")}))
    return out


def create_topup_checkout_session(db: Session, organization: Organization, amount_micro: int, *, success_url: str | None = None, cancel_url: str | None = None, attribution: dict | None = None) -> dict:
    if billing.unlimited(organization.id):
        raise err("forbidden", NO_PAYMENT)
    settings = get_settings()
    customer_id = get_or_create_customer(db, organization)
    meta = {"purpose": "wallet_topup", "organization_id": organization.id,
            "amount_micro": str(amount_micro)}
    session = _stripe().checkout.Session.create(
        mode="payment",
        customer=customer_id,
        customer_update={"address": "auto", "name": "auto"},
        line_items=[{
            "quantity": 1,
            "price_data": {
                "currency": "usd",
                "unit_amount": _cents(amount_micro),
                "product_data": {"name": "RouterGrowth wallet credit",
                                 "tax_code": "txcd_10103001"},
            },
        }],
        automatic_tax={"enabled": settings.stripe_automatic_tax},
        billing_address_collection="required",
        tax_id_collection={"enabled": True},
        invoice_creation={"enabled": True, "invoice_data": {"metadata": meta}},
        payment_intent_data={"setup_future_usage": "off_session", "metadata": meta},
        metadata={**meta, **checkout_attribution(organization, attribution)},
        success_url=success_url or f"{settings.public_web_url}/dashboard?topup=success&session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=cancel_url or f"{settings.public_web_url}/dashboard?topup=cancelled",
    )
    return {"id": session["id"], "url": session["url"]}



def saved_payment_method(customer_id: str) -> str | None:
    stripe = _stripe()
    customer = _plain(stripe.Customer.retrieve(customer_id))
    default = (customer.get("invoice_settings") or {}).get("default_payment_method")
    if default:
        return default
    methods = stripe.PaymentMethod.list(customer=customer_id, type="card", limit=1)
    return methods["data"][0]["id"] if methods["data"] else None


def get_auto_topup(db: Session, organization_id: str) -> AutoTopupSetting:
    setting = db.query(AutoTopupSetting).filter_by(organization_id=organization_id).first()
    if setting is None:
        setting = AutoTopupSetting(organization_id=organization_id)
        db.add(setting)
        db.commit()
    return setting


def configure_auto_topup(db: Session, organization: Organization, enabled: bool,
                         threshold_micro: int, amount_micro: int) -> AutoTopupSetting:
    if enabled:
        if billing.unlimited(organization.id):
            raise err("forbidden", NO_PAYMENT)
        if amount_micro < 10_000_000:
            raise err("invalid_request", "Minimum auto top-up amount is $10.00.")
        if threshold_micro < 0:
            raise err("invalid_request", "The balance threshold cannot be negative.")
        _cents(amount_micro)
        customer_id = get_or_create_customer(db, organization)
        pm = saved_payment_method(customer_id)
        if pm is None:
            raise err("invalid_request",
                      "No saved payment method. Complete one checkout top-up first; the card is saved for reuse.")
        _stripe().Customer.modify(customer_id, invoice_settings={"default_payment_method": pm})
    setting = get_auto_topup(db, organization.id)
    setting.enabled = enabled
    setting.threshold_micro = threshold_micro
    setting.amount_micro = amount_micro
    setting.last_error = None
    db.commit()
    return setting


def maybe_auto_topup(db: Session, organization_id: str) -> None:
    """Refill via an auto-charged Stripe invoice when the balance crosses the
    threshold. Called after usage settles; must never break billing, so all
    Stripe failures are recorded and swallowed."""
    if billing.unlimited(organization_id) or not is_configured():
        return
    setting = db.query(AutoTopupSetting).filter_by(organization_id=organization_id).first()
    if setting is None or not setting.enabled:
        return
    now = datetime.now(timezone.utc)
    if setting.last_attempt_at is not None:
        last = setting.last_attempt_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        wait = AUTO_TOPUP_FAILURE_BACKOFF if setting.last_error else AUTO_TOPUP_COOLDOWN
        if now - last < wait:
            return
    wallet = billing.get_or_create_wallet(db, organization_id)
    if billing.available_micro(wallet) >= setting.threshold_micro:
        return
    setting.last_attempt_at = now
    db.commit()
    invoice_id = None
    try:
        stripe = _stripe()
        organization = db.get(Organization, organization_id)
        customer_id = get_or_create_customer(db, organization)
        meta = {"purpose": "wallet_auto_topup", "organization_id": organization_id,
                "amount_micro": str(setting.amount_micro)}
        invoice = stripe.Invoice.create(
            customer=customer_id,
            currency="usd",
            collection_method="charge_automatically",
            auto_advance=True,
            automatic_tax={"enabled": get_settings().stripe_automatic_tax},
            pending_invoice_items_behavior="exclude",
            metadata=meta,
        )
        invoice_id = invoice["id"]
        stripe.InvoiceItem.create(
            customer=customer_id,
            invoice=invoice_id,
            amount=_cents(setting.amount_micro),
            currency="usd",
            description="RouterGrowth wallet credit (auto top-up)",
            tax_code="txcd_10103001",
        )
        finalized = _plain(stripe.Invoice.finalize_invoice(invoice_id))
        if finalized.get("status") == "open" and finalized.get("amount_due", 0) > 0:
            stripe.Invoice.pay(invoice_id)
    except Exception as exc:
        log.exception("auto top-up failed org=%s", organization_id)
        setting.last_error = _refill_error(exc, invoice_id)[:500]
        db.commit()
        _discard_invoice(invoice_id)


def _refill_error(exc: Exception, invoice_id: str | None) -> str:
    """The line the dashboard shows under auto top-up. A card failure names
    the bank's reason and the card, so the owner knows which card to replace;
    the invoice id stays last for support."""
    error = (getattr(exc, "json_body", None) or {}).get("error") or {}
    code = error.get("code")
    if code not in ("card_declined", "expired_card", "incorrect_cvc", "processing_error",
                    "authentication_required", "invoice_payment_intent_requires_action"):
        return f"{exc} (invoice {invoice_id})" if invoice_id else str(exc)
    card = (error.get("payment_method") or {}).get("card") or {}
    brand = (card.get("display_brand") or card.get("brand") or "card").replace("_", " ").title()
    which = f"{brand} ending {card['last4']}" if card.get("last4") else "the saved card"
    if code in ("authentication_required", "invoice_payment_intent_requires_action"):
        why = f"the bank asked to confirm the charge on {which}, which an automatic refill cannot do"
    else:
        why = f"{which} was declined by the bank ({error.get('decline_code') or code})"
    return (f"{why}. Top up once with a card that works: auto top-up charges the card "
            f"of your latest top-up. Invoice {invoice_id}.")


def _refill_with_checkout_card(db: Session, organization_id: str, payment_intent_id: str | None) -> None:
    """The card a checkout top-up was just paid with becomes the one auto
    top-up charges, and a refill error clears since that card works. Never fails the credit it follows."""
    row = db.query(StripeCustomer).filter_by(organization_id=organization_id).first()
    if not payment_intent_id or row is None or not is_configured():
        return
    try:
        stripe = _stripe()
        intent = _plain(stripe.PaymentIntent.retrieve(payment_intent_id))
        method = intent.get("payment_method")
        method = method.get("id") if isinstance(method, dict) else method
        if not method or intent.get("customer") != row.stripe_customer_id:
            return
        stripe.Customer.modify(row.stripe_customer_id, invoice_settings={"default_payment_method": method})
    except Exception:
        log.exception("could not make the checkout card the refill card org=%s", organization_id)
        return
    setting = db.query(AutoTopupSetting).filter_by(organization_id=organization_id).first()
    if setting is not None and setting.last_error:
        setting.last_error = None
        db.commit()


def _discard_invoice(invoice_id: str | None) -> None:
    """Remove an invoice left behind by a failed refill. An empty draft with
    auto_advance would otherwise be finalized by Stripe an hour later as a $0
    paid invoice, and its invoice.paid webhook would credit the wallet for
    money that was never charged (seen 2026-09-10)."""
    if not invoice_id:
        return
    stripe = _stripe()
    try:
        invoice = _plain(stripe.Invoice.retrieve(invoice_id))
        if invoice.get("status") == "draft":
            stripe.Invoice.delete(invoice_id)
        elif invoice.get("status") == "open":
            stripe.Invoice.void_invoice(invoice_id)
    except Exception:
        log.exception("could not discard auto top-up invoice %s", invoice_id)



INVOICE_STATUSES = ("paid", "open")
_INVOICE_ID = re.compile(r"in_[A-Za-z0-9]{1,128}")

SELLER = {
    "name": "RouterGrowth",
    "legal_name": "Altria LLC",
    "address": ["1309 Coffeen Avenue STE 1200", "Sheridan, Wyoming 82801", "United States"],
    "email": "hello@routergrowth.com",
}


def _dollars(cents) -> str:
    return f"{int(cents or 0) / 100:.2f}"


def _when(ts) -> str | None:
    return datetime.fromtimestamp(int(ts), timezone.utc).isoformat() if ts else None


def _invoice_summary(invoice: dict, plan_key: str | None) -> dict:
    """One row of the list. `plan_key` is the plan the invoice paid for, when
    it opened a plan period."""
    from . import plans
    purpose = (invoice.get("metadata") or {}).get("purpose")
    if purpose == "wallet_topup":
        kind, description = "topup", "Wallet top-up"
    elif purpose == "wallet_auto_topup":
        kind, description = "auto_topup", "Auto top-up"
    elif plans.subscription_of_invoice(invoice):
        plan = plans.PLANS.get(plan_key)
        kind, description = "plan", f"{plan.name} plan" if plan else "Monthly plan"
    else:
        lines = (invoice.get("lines") or {}).get("data") or []
        kind, description = "other", (lines[0].get("description") if lines else None) or "Payment"
    due = invoice["status"] == "open"
    return {
        "id": invoice["id"], "number": invoice.get("number"), "kind": kind, "description": description,
        "status": invoice["status"],
        "total": _dollars(invoice.get("total")),
        "currency": (invoice.get("currency") or "usd").upper(),
        "created_at": _when(invoice.get("created")),
        "paid_at": _when((invoice.get("status_transitions") or {}).get("paid_at")),
        "pay_url": invoice.get("hosted_invoice_url") if due else None,
    }


def _plan_keys(db: Session, invoice_ids: list[str]) -> dict:
    from .models import PlanPeriod
    if not invoice_ids:
        return {}
    return dict(db.query(PlanPeriod.stripe_invoice_id, PlanPeriod.plan)
                .filter(PlanPeriod.stripe_invoice_id.in_(invoice_ids)))


def _is_document(invoice: dict) -> bool:
    return invoice.get("status") in INVOICE_STATUSES and int(invoice.get("total") or 0) > 0


def list_invoices(db: Session, organization_id: str) -> dict:
    """The workspace's invoices, newest first: Stripe issues one per card
    top-up, auto top-up and plan payment. Read from Stripe on every call,
    nothing is stored. A workspace that never paid by card has no Stripe
    customer and gets an empty list without one being created."""
    row = db.query(StripeCustomer).filter_by(organization_id=organization_id).first()
    if row is None or not is_configured():
        return {"items": [], "has_more": False}
    try:
        page = _plain(_stripe().Invoice.list(customer=row.stripe_customer_id, limit=100))
    except Exception:
        log.exception("could not list invoices org=%s", organization_id)
        raise err("provider_error", "Invoices could not be loaded from Stripe. Try again in a moment.")
    invoices = [i for i in page.get("data") or [] if _is_document(i)]
    plan_of = _plan_keys(db, [i["id"] for i in invoices])
    return {"items": [_invoice_summary(i, plan_of.get(i["id"])) for i in invoices],
            "has_more": bool(page.get("has_more"))}


def _bill_to(invoice: dict) -> dict:
    address = invoice.get("customer_address") or {}
    town = ", ".join(x for x in (address.get("city"),
                                 " ".join(x for x in (address.get("state"), address.get("postal_code")) if x)) if x)
    return {
        "name": invoice.get("customer_name"), "email": invoice.get("customer_email"),
        "address": [x for x in (address.get("line1"), address.get("line2"), town) if x],
        "country": address.get("country"),
        "tax_ids": [f"{str(t.get('type') or '').replace('_', ' ').upper()} {t['value']}".strip()
                    for t in invoice.get("customer_tax_ids") or [] if t.get("value")],
    }


def _lines(invoice: dict) -> list[dict]:
    out = []
    for line in (invoice.get("lines") or {}).get("data") or []:
        amount, quantity = int(line.get("amount") or 0), int(line.get("quantity") or 1) or 1
        period = line.get("period") or {}
        spans = period.get("start") and period.get("end") and period["end"] > period["start"]
        out.append({
            "description": line.get("description") or "RouterGrowth",
            "quantity": quantity, "unit_amount": f"{amount / quantity / 100:.2f}", "amount": _dollars(amount),
            "period": {"start": _when(period["start"]), "end": _when(period["end"])} if spans else None,
        })
    return out


def _taxes(invoice: dict) -> list[dict]:
    rows = invoice.get("total_taxes")
    if rows is None:
        rows = invoice.get("total_tax_amounts") or []
    out = []
    for t in rows:
        reverse = t.get("taxability_reason") == "reverse_charge"
        if int(t.get("amount") or 0) or reverse:
            out.append({"label": "Tax (reverse charge)" if reverse else "Tax", "amount": _dollars(t.get("amount"))})
    return out


def get_invoice(db: Session, organization_id: str, invoice_id: str) -> dict:
    """One invoice in full, for the dashboard to draw: who issued it, who it
    bills, its lines and its totals. Another workspace's invoice, a draft or
    a voided one reads as not found."""
    missing = err("not_found", "No such invoice in this workspace.")
    row = db.query(StripeCustomer).filter_by(organization_id=organization_id).first()
    if row is None or not is_configured() or not _INVOICE_ID.fullmatch(invoice_id):
        raise missing
    try:
        invoice = _plain(_stripe().Invoice.retrieve(invoice_id))
    except Exception as exc:
        if getattr(exc, "code", None) == "resource_missing":
            raise missing
        log.exception("could not read invoice %s org=%s", invoice_id, organization_id)
        raise err("provider_error", "The invoice could not be loaded from Stripe. Try again in a moment.")
    customer = invoice.get("customer")
    if (customer.get("id") if isinstance(customer, dict) else customer) != row.stripe_customer_id \
            or not _is_document(invoice):
        raise missing
    return _invoice_document(invoice, _plan_keys(db, [invoice["id"]]).get(invoice["id"]))


def _invoice_document(invoice: dict, plan_key: str | None) -> dict:
    transitions = invoice.get("status_transitions") or {}
    issued = transitions.get("finalized_at") or invoice.get("created")
    return {
        **_invoice_summary(invoice, plan_key),
        "issued_at": _when(issued),
        "due_at": _when(invoice.get("due_date") or issued),
        "seller": SELLER,
        "bill_to": _bill_to(invoice),
        "lines": _lines(invoice),
        "subtotal": _dollars(invoice.get("subtotal")),
        "taxes": _taxes(invoice),
        "amount_paid": _dollars(invoice.get("amount_paid")),
        "amount_due": _dollars(invoice.get("amount_remaining")),
    }



def parse_event(payload: bytes, signature: str) -> dict:
    settings = get_settings()
    if not settings.stripe_webhook_secret:
        raise err("internal_error", "STRIPE_WEBHOOK_SECRET is not configured.")
    stripe = _stripe()
    try:
        event = stripe.Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)
    except Exception:
        raise err("invalid_request", "Stripe webhook signature verification failed.")
    return _plain(event)


def _already_recorded(db: Session, reference: str) -> bool:
    return db.query(WalletLedgerEntry).filter_by(reference=reference).first() is not None


def _cards(db: Session, organization_id: str) -> set[str]:
    """Fingerprints of the cards saved on the workspace's Stripe customer.
    Checkout saves the paying card (setup_future_usage), so this covers every
    card a top-up was paid with."""
    row = db.query(StripeCustomer).filter_by(organization_id=organization_id).first()
    if row is None or not is_configured():
        return set()
    methods = _plain(_stripe().Customer.list_payment_methods(row.stripe_customer_id, type="card", limit=100))
    return {m["card"]["fingerprint"] for m in methods.get("data", []) if (m.get("card") or {}).get("fingerprint")}


def _check_referral_payers(db: Session, organization_id: str) -> list[str]:
    """Before any bonus: a live referral whose two workspaces pay with the
    same card is one payer referring itself, and is removed. Stripe is asked
    only when a referral could still pay out on either side of this one."""
    referrer = referrals.live_referrer(db, organization_id)
    referred = referrals.live_referred(db, organization_id)
    if referrer is None and not referred:
        return []
    referrals.record_cards(db, organization_id, _cards(db, organization_id))
    if referrer is not None:
        referrals.record_cards(db, referrer.id, _cards(db, referrer.id))
    for other in referred:
        if not referrals.cards(db, other.id):
            referrals.record_cards(db, other.id, _cards(db, other.id))
    return referrals.unlink_shared_payers(db, organization_id)


def _credit_topup(db: Session, organization_id: str, amount_micro: int,
                  reference: str, note: str) -> str:
    if _already_recorded(db, reference):
        return "duplicate"
    wallet = billing.get_or_create_wallet(db, organization_id)
    billing.credit(db, wallet.id, amount_micro, "topup", reference=reference, note=note)
    try:
        _check_referral_payers(db, organization_id)
    except Exception:
        db.rollback()
        log.exception("referral card check failed org=%s", organization_id)
    try:
        referrals.maybe_grant_deposit_bonus(db, organization_id, amount_micro, reference)
    except Exception:
        log.exception("referral bonus check failed org=%s", organization_id)
    return "credited"


def _topup_entry(db: Session, charge: dict) -> WalletLedgerEntry | None:
    """The top-up a charge paid for. Checkout top-ups are recorded under the
    payment intent, auto top-ups under the invoice, which newer Stripe API
    versions no longer put on the charge: those fall back to the cents."""
    refs = [r for r in (charge.get("payment_intent"), charge.get("invoice")) if isinstance(r, str)]
    if not refs:
        return None
    entry = (db.query(WalletLedgerEntry)
             .filter(WalletLedgerEntry.type == "topup", WalletLedgerEntry.reference.in_(refs)).first())
    if entry is None:
        paid = db.query(X402Payment).filter(X402Payment.stripe_payment_intent_id.in_(refs)).first()
        if paid is not None and paid.reference:
            entry = db.query(WalletLedgerEntry).filter_by(type="topup", reference=paid.reference).first()
    return entry


def _wallet_share(entry: WalletLedgerEntry | None, charge: dict, cents: int) -> int:
    """What `cents` of a charge put in the wallet: the top-up's pre-tax credit,
    pro rata, since the charge includes any tax. Without a matching top-up,
    the cents themselves."""
    total = int(charge.get("amount") or 0)
    if entry is None or total <= 0:
        return cents * 10_000
    return entry.amount_micro * min(cents, total) // total


def _record_refund(db: Session, organization_id: str, charge: dict) -> str:
    """Debit what the charge refunded since the last event. Newer API versions
    leave the refund list off the charge, so the cumulative amount_refunded is
    the source; each level is recorded once (refund:<charge>:<cents>), which
    makes retries and out-of-order events no-ops."""
    total = int(charge.get("amount_refunded") or 0)
    if not total:
        total = sum(int(r.get("amount") or 0) for r in (charge.get("refunds") or {}).get("data") or [])
    reference = f"refund:{charge['id']}:{total}"
    if total <= 0 or _already_recorded(db, reference):
        return "duplicate"
    wallet = billing.get_or_create_wallet(db, organization_id)
    note = f"Stripe refund on charge {charge['id']}"
    debited = -sum(a for (a,) in db.query(WalletLedgerEntry.amount_micro)
                   .filter_by(wallet_id=wallet.id, type="refund", note=note))
    entry = _topup_entry(db, charge)
    refunded = _wallet_share(entry, charge, total)
    if refunded - debited <= 0:
        return "duplicate"
    billing.debit(db, wallet.id, refunded - debited, "refund", reference=reference, note=note)
    if entry is not None:
        try:
            referrals.reverse_bonus_for_deposit(db, organization_id, entry.reference,
                                                entry.amount_micro - refunded, "its deposit was refunded")
        except Exception:
            log.exception("referral bonus reversal failed org=%s", organization_id)
    return "debited"


def _dispute_charge(dispute: dict) -> dict:
    """The disputed charge; the dispute event carries only its id."""
    charge = dispute.get("charge")
    return charge if isinstance(charge, dict) else _plain(_stripe().Charge.retrieve(charge))


def _record_dispute(db: Session, dispute: dict) -> str:
    """Stripe took a disputed payment back: the wallet gives up what the charge
    credited, and a referral bonus that deposit earned goes with it."""
    reference = f"dispute:{dispute['id']}"
    if _already_recorded(db, reference):
        return "duplicate"
    charge = _dispute_charge(dispute)
    row = db.query(StripeCustomer).filter_by(stripe_customer_id=charge.get("customer")).first()
    if row is None:
        return "unknown_customer"
    entry = _topup_entry(db, charge)
    if entry is None:
        from . import plans
        invoice_id = plans.plan_invoice_of_charge(db, charge)
        if invoice_id:
            return plans.revoke_invoice(db, invoice_id, f"disputed ({dispute['id']})")
    amount = _wallet_share(entry, charge, int(dispute.get("amount") or 0))
    if amount <= 0:
        return "ignored"
    wallet = billing.get_or_create_wallet(db, row.organization_id)
    billing.debit(db, wallet.id, amount, "chargeback", reference=reference,
                  note=f"Stripe dispute {dispute['id']} on charge {charge['id']} ({dispute.get('reason') or 'no reason'})")
    if entry is not None:
        kept = entry.amount_micro - amount - _wallet_share(entry, charge, int(charge.get("amount_refunded") or 0))
        try:
            referrals.reverse_bonus_for_deposit(db, row.organization_id, entry.reference, kept,
                                                "its deposit was disputed")
        except Exception:
            log.exception("referral bonus reversal failed org=%s", row.organization_id)
    return "debited"


def _record_reinstatement(db: Session, dispute: dict) -> str:
    """The dispute was won and Stripe returned the money: the wallet gets back
    what the chargeback took. A bonus reversed by the dispute stays reversed."""
    withdrawn = db.query(WalletLedgerEntry).filter_by(type="chargeback", reference=f"dispute:{dispute['id']}").first()
    reference = f"dispute_reinstated:{dispute['id']}"
    if withdrawn is None:
        return "ignored"
    if _already_recorded(db, reference):
        return "duplicate"
    billing.credit(db, withdrawn.wallet_id, -withdrawn.amount_micro, "chargeback", reference=reference,
                   note=f"Stripe dispute {dispute['id']} won: funds reinstated")
    return "credited"


def handle_event(db: Session, event: dict) -> dict:
    kind = event["type"]
    obj = event["data"]["object"]
    meta = obj.get("metadata") or {}
    purpose = meta.get("purpose")

    if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        if purpose == "wallet_topup" and obj.get("payment_status") == "paid":
            subtotal = obj.get("amount_subtotal")
            if subtotal is not None and subtotal != _cents(int(meta["amount_micro"])):
                log.error("checkout amount mismatch session=%s subtotal=%s expected=%s",
                          obj["id"], subtotal, _cents(int(meta["amount_micro"])))
                return {"handled": True, "outcome": "amount_mismatch"}
            reference = obj.get("payment_intent") or obj["id"]
            outcome = _credit_topup(db, meta["organization_id"], int(meta["amount_micro"]),
                                    reference, "Stripe Checkout top-up")
            if outcome == "credited":
                _refill_with_checkout_card(db, meta["organization_id"], obj.get("payment_intent"))
            return {"handled": True, "outcome": outcome}

    elif kind == "invoice.paid":
        if purpose == "wallet_auto_topup":
            amount_micro = int(meta["amount_micro"])
            paid = obj.get("amount_paid")
            if paid != _cents(amount_micro) or obj.get("currency", "usd") != "usd":
                setting = db.query(AutoTopupSetting).filter_by(
                    organization_id=meta["organization_id"]).first()
                if setting is not None:
                    setting.last_error = (f"invoice {obj['id']} paid {paid} {obj.get('currency')} "
                                          f"but the refill was {_cents(amount_micro)} usd cents; not credited")
                    db.commit()
                log.error("auto top-up amount mismatch invoice=%s paid=%s expected=%s",
                          obj["id"], paid, _cents(amount_micro))
                return {"handled": True, "outcome": "amount_mismatch"}
            outcome = _credit_topup(db, meta["organization_id"], amount_micro,
                                    obj["id"], "Stripe auto top-up invoice")
            if outcome == "credited":
                setting = db.query(AutoTopupSetting).filter_by(
                    organization_id=meta["organization_id"]).first()
                if setting is not None and setting.last_error:
                    setting.last_error = None
                    db.commit()
            return {"handled": True, "outcome": outcome}
        from . import plans
        if plans.subscription_of_invoice(obj):
            return {"handled": True, "outcome": plans.record_paid_invoice(db, obj)}

    elif kind in ("customer.subscription.created", "customer.subscription.updated",
                  "customer.subscription.deleted"):
        from . import plans
        return {"handled": True, "outcome": plans.sync_subscription(db, obj)}

    elif kind == "invoice.payment_failed":
        if purpose == "wallet_auto_topup":
            setting = db.query(AutoTopupSetting).filter_by(
                organization_id=meta["organization_id"]).first()
            if setting is not None and obj["id"] not in (setting.last_error or ""):
                setting.last_error = f"the charge on the saved card failed. Invoice {obj['id']}."
                db.commit()
            return {"handled": True, "outcome": "recorded_failure"}

    elif kind == "charge.refunded":
        row = db.query(StripeCustomer).filter_by(stripe_customer_id=obj.get("customer")).first()
        if row is not None:
            if _topup_entry(db, obj) is None:
                from . import plans
                invoice_id = plans.plan_invoice_of_charge(db, obj)
                if invoice_id:
                    return {"handled": True, "outcome": plans.record_refund(db, invoice_id, obj)}
            return {"handled": True, "outcome": _record_refund(db, row.organization_id, obj)}

    elif kind == "charge.dispute.funds_withdrawn":
        return {"handled": True, "outcome": _record_dispute(db, obj)}

    elif kind == "charge.dispute.funds_reinstated":
        return {"handled": True, "outcome": _record_reinstatement(db, obj)}

    return {"handled": False, "type": kind}
