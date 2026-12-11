"""Priced by the catalog."""

import logging
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, literal, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import abuse, billing, pricing
from .config import get_settings
from .models import (ApiRun, Organization, OrganizationMembership, PaymentFingerprint, ProviderAttempt,
                     ReferralCode, ReferralPartner, User, WalletLedgerEntry, utcnow)

log = logging.getLogger("routergrowth.referrals")

_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

_LEGACY_MIN_TOPUP_MICRO = 0

NO_END = datetime(9999, 12, 31, tzinfo=timezone.utc)

_FREE_CREDIT_TYPES = ("promotional_credit", "referral_credit")


def _new_code() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(8))


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def ensure_code(db: Session, organization_id: str) -> ReferralCode:
    row = db.query(ReferralCode).filter_by(organization_id=organization_id).first()
    if row is None:
        for _ in range(5):
            code = _new_code()
            if db.query(ReferralCode).filter_by(code=code).first() is None:
                break
        row = ReferralCode(organization_id=organization_id, code=code)
        db.add(row)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            row = db.query(ReferralCode).filter_by(organization_id=organization_id).one()
    return row


def _member_emails(db: Session, organization_id: str) -> list[str]:
    return [e for (e,) in db.query(User.email)
            .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
            .filter(OrganizationMembership.organization_id == organization_id).all()]


def _same_owner(email: str, others: list[str]) -> bool:
    """The same mailbox under another spelling (+tag, Gmail dots), or the same
    company domain. A shared free-mail domain says nothing about the owner."""
    key, domain = abuse.email_key(email), abuse.email_domain(email)
    return any(abuse.email_key(o) == key
               or (abuse.email_domain(o) == domain and domain not in abuse.FREE_MAIL)
               for o in others)


def partner_terms(db: Session, organization_id: str | None) -> ReferralPartner | None:
    if organization_id is None:
        return None
    return db.query(ReferralPartner).filter_by(organization_id=organization_id).first()


def partner_window_end(partner: ReferralPartner) -> datetime:
    if partner.commission_days is None:
        return NO_END
    return utcnow() + timedelta(days=partner.commission_days)


def attach_referral(db: Session, org: Organization, code: str | None, email: str) -> bool:
    """Link a freshly created organization to its referrer. Best effort: an
    unknown code never blocks account creation, and neither does a signup
    from the referrer's own mailbox or company, which is created unlinked.
    Records the bonus minimum in force, which the workspace keeps. Caller commits."""
    if not code:
        return False
    row = db.query(ReferralCode).filter_by(code=code.strip().lower()).first()
    if row is None or row.organization_id == org.id:
        return False
    if _same_owner(email, _member_emails(db, row.organization_id)):
        log.info("referral code %s not linked: the signup shares the referrer's mailbox or domain", row.code)
        return False
    settings = get_settings()
    partner = partner_terms(db, row.organization_id)
    org.referred_by_org_id = row.organization_id
    org.referral_commission_until = (partner_window_end(partner) if partner else
                                     utcnow() + timedelta(days=settings.referral_commission_days))
    org.referral_min_topup_micro = settings.referral_min_topup_micro
    return True


def _min_topup_micro(org: Organization) -> int:
    return org.referral_min_topup_micro or _LEGACY_MIN_TOPUP_MICRO


def _signup_bonus_partner(db: Session, org: Organization) -> ReferralPartner | None:
    """The referrer's partner terms when they give the bonus at signup."""
    partner = partner_terms(db, org.referred_by_org_id)
    return partner if partner is not None and partner.signup_bonus_micro > 0 else None


def _bonus_minimum_micro(db: Session, org: Organization) -> int:
    """What a deposit must be, and what a refund must leave, for the bonus."""
    return 1 if _signup_bonus_partner(db, org) else _min_topup_micro(org)


def _claim_and_credit_bonus(db: Session, organization_id: str, amount_micro: int,
                            reference: str, note: str) -> bool:
    if amount_micro <= 0:
        return False
    wallet = billing.get_or_create_wallet(db, organization_id)
    claimed = db.execute(update(Organization)
                         .where(Organization.id == organization_id,
                                Organization.referral_bonus_granted_at.is_(None))
                         .values(referral_bonus_granted_at=utcnow()))
    if claimed.rowcount != 1:
        db.rollback()
        return False
    billing.credit(db, wallet.id, amount_micro, "referral_credit", reference=reference, note=note)
    return True


def grant_signup_bonus(db: Session, organization_id: str, email: str) -> int:
    """A partner's referral gets its bonus once the inbox is proven (a code
    sign-in, a social login, an emailed link, or the verification of an
    instant signup); callers call this only at those points. Returns the
    micro-USD granted. Disposable domains get none. Commits."""
    org = db.get(Organization, organization_id)
    if org is None or org.referral_bonus_granted_at is not None or abuse.is_disposable(email):
        return 0
    partner = _signup_bonus_partner(db, org)
    if partner is None:
        return 0
    amount = partner.signup_bonus_micro
    granted = _claim_and_credit_bonus(db, organization_id, amount, f"referral_bonus:signup:{organization_id}",
                                      "referral bonus: signed up with a partner's link")
    return amount if granted else 0


def maybe_grant_deposit_bonus(db: Session, organization_id: str,
                              amount_micro: int, reference: str) -> bool:
    """First qualifying deposit on a referred workspace: credit the bonus.
    Called from every path that credits a top-up; the granted_at flag makes it
    idempotent across webhook retries."""
    org = db.get(Organization, organization_id)
    if (org is None or org.referred_by_org_id is None
            or org.referral_bonus_granted_at is not None
            or amount_micro < _bonus_minimum_micro(db, org)):
        return False
    partner = _signup_bonus_partner(db, org)
    bonus = partner.signup_bonus_micro if partner else get_settings().referral_bonus_micro
    return _claim_and_credit_bonus(db, organization_id, bonus, f"referral_bonus:{reference}",
                                   f"referral bonus: first deposit of ${billing.from_micro(amount_micro)}")


def _run_cost_micro(db: Session, run: ApiRun) -> int:
    """What the run cost the platform. A settling attempt whose provider cost
    could not be read counts at the cost its charge implies (the charge over
    the workspace's markup): an unknown cost is not a free call, and reading it
    as zero would share the whole charge as margin."""
    cost = run.provider_cost_micro
    settling = (db.query(ProviderAttempt).filter_by(run_id=run.id)
                .order_by(ProviderAttempt.created_at.desc()).first())
    if cost is None or (settling is not None and settling.cost_micro is None):
        bps = max(pricing.workspace_markup_bps(db, run.organization_id), pricing.MIN_MARKUP_BPS)
        cost = (cost or 0) + run.charged_micro * 10_000 // bps
    return cost


def _paid_micro(db: Session, run: ApiRun) -> int:
    """How much of the run's charge deposited money paid for. Free credit (the
    signup credit, a referral bonus, a trial) counts as spent first, in
    settlement order. Two runs settling at the same instant may each miss the
    other, which can only count a little more as free."""
    wallet = billing.get_or_create_wallet(db, run.organization_id)
    free = (db.query(func.coalesce(func.sum(WalletLedgerEntry.amount_micro), 0))
            .filter(WalletLedgerEntry.wallet_id == wallet.id,
                    WalletLedgerEntry.type.in_(_FREE_CREDIT_TYPES)).scalar())
    spent_before = (db.query(func.coalesce(func.sum(ApiRun.charged_micro), 0))
                    .filter(ApiRun.organization_id == run.organization_id, ApiRun.environment == "live",
                            ApiRun.id != run.id, ApiRun.charged_micro > 0).scalar())
    free_left = max(0, int(free or 0) - int(spent_before or 0))
    return max(0, run.charged_micro - free_left)


def record_commission(db: Session, run: ApiRun) -> bool:
    """After a run settles: pay the referrer their share of the margin, at
    the partner's terms when the referrer is a partner.
    Must never break billing; the executor wraps this in a try/except."""
    if not run.charged_micro or run.environment != "live" or billing.unlimited(run.organization_id):
        return False
    org = db.get(Organization, run.organization_id)
    if org is None or org.referred_by_org_id is None:
        return False
    until = _aware(org.referral_commission_until)
    if until is None or datetime.now(timezone.utc) >= until:
        return False
    if db.get(Organization, org.referred_by_org_id) is None:
        return False
    margin = run.charged_micro - _run_cost_micro(db, run)
    partner = partner_terms(db, org.referred_by_org_id)
    if partner is None:
        commission = margin * get_settings().referral_commission_bps // 10_000
    else:
        commission = margin * _paid_micro(db, run) * partner.commission_bps // (run.charged_micro * 10_000)
    if commission <= 0:
        return False
    wallet = billing.get_or_create_wallet(db, org.referred_by_org_id)
    reference = f"referral:{run.id}"
    if (db.query(WalletLedgerEntry.id)
            .filter_by(wallet_id=wallet.id, type="referral_commission", reference=reference).first()):
        return False
    billing.credit(db, wallet.id, commission, "referral_commission", reference=reference,
                   note="revenue share on a referred workspace's usage")
    return True



def _reverse(db: Session, wallet_id: str, amount_micro: int, type_: str, reference: str, note: str) -> bool:
    """Debit a reward back once; the reference makes a replayed event a no-op.
    The wallet may go negative when the reward was already spent."""
    if amount_micro <= 0 or db.query(WalletLedgerEntry.id).filter_by(wallet_id=wallet_id, reference=reference).first():
        return False
    billing.debit(db, wallet_id, amount_micro, type_, reference=reference, note=note)
    return True


def reverse_bonus_for_deposit(db: Session, organization_id: str, topup_reference: str,
                              kept_micro: int, why: str) -> bool:
    """A refund or chargeback on the deposit that earned the bonus: the bonus
    goes once what the workspace kept of that deposit is below the minimum it
    qualified at. The workspace does not earn it again."""
    org = db.get(Organization, organization_id)
    if org is None:
        return False
    wallet = billing.get_or_create_wallet(db, organization_id)
    bonus = (db.query(WalletLedgerEntry)
             .filter_by(wallet_id=wallet.id, type="referral_credit", reference=f"referral_bonus:{topup_reference}")
             .first())
    if bonus is None or kept_micro >= _bonus_minimum_micro(db, org):
        return False
    return _reverse(db, wallet.id, bonus.amount_micro, "referral_credit", f"reversal:{bonus.id}",
                    f"reverses {bonus.id}: referral bonus, {why}")


def _live(org: Organization) -> bool:
    """A link that can still pay: the bonus not earned yet, or the share window open."""
    if org.referred_by_org_id is None:
        return False
    until = _aware(org.referral_commission_until)
    return org.referral_bonus_granted_at is None or (until is not None and datetime.now(timezone.utc) < until)


def live_referrer(db: Session, organization_id: str) -> Organization | None:
    org = db.get(Organization, organization_id)
    return db.get(Organization, org.referred_by_org_id) if org is not None and _live(org) else None


def live_referred(db: Session, organization_id: str) -> list[Organization]:
    return [o for o in db.query(Organization).filter_by(referred_by_org_id=organization_id).all() if _live(o)]


def cards(db: Session, organization_id: str) -> set[str]:
    return {f for (f,) in db.query(PaymentFingerprint.fingerprint).filter_by(organization_id=organization_id)}


def record_cards(db: Session, organization_id: str, fingerprints: set[str]) -> None:
    """Remember the cards a workspace pays with (Stripe card fingerprints)."""
    new = set(fingerprints) - cards(db, organization_id)
    if not new:
        return
    db.add_all(PaymentFingerprint(organization_id=organization_id, fingerprint=f) for f in new)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def unlink_shared_payers(db: Session, organization_id: str) -> list[str]:
    """Undo every live referral between this workspace and one that pays with
    a card this one pays with: one payer on both sides is a self-referral.
    Returns the ids of the referred workspaces unlinked."""
    mine = cards(db, organization_id)
    if not mine:
        return []
    referrer = live_referrer(db, organization_id)
    pairs = [db.get(Organization, organization_id)] if referrer and cards(db, referrer.id) & mine else []
    pairs += [o for o in live_referred(db, organization_id) if cards(db, o.id) & mine]
    for referred in pairs:
        _unlink(db, referred)
    return [o.id for o in pairs]


def _unlink(db: Session, referred: Organization) -> None:
    """Remove a self-referral's link; the bonus it paid leaves the referred
    wallet and the commissions it paid leave the referrer's."""
    referrer_id = referred.referred_by_org_id
    referred.referred_by_org_id = None
    referred.referral_commission_until = None
    db.commit()
    log.warning("referral %s -> %s removed: both workspaces pay with the same card", referrer_id, referred.id)
    why = "the referral was between workspaces paying with the same card"
    wallet = billing.get_or_create_wallet(db, referred.id)
    for bonus in (db.query(WalletLedgerEntry)
                  .filter(WalletLedgerEntry.wallet_id == wallet.id, WalletLedgerEntry.type == "referral_credit",
                          WalletLedgerEntry.reference.like("referral_bonus:%")).all()):
        _reverse(db, wallet.id, bonus.amount_micro, "referral_credit", f"reversal:{bonus.id}",
                 f"reverses {bonus.id}: referral bonus, {why}")
    if referrer_id is None or db.get(Organization, referrer_id) is None:
        return
    earned = billing.get_or_create_wallet(db, referrer_id)
    paid = (db.query(func.coalesce(func.sum(WalletLedgerEntry.amount_micro), 0))
            .join(ApiRun, WalletLedgerEntry.reference == literal("referral:") + ApiRun.id)
            .filter(WalletLedgerEntry.wallet_id == earned.id, WalletLedgerEntry.type == "referral_commission",
                    ApiRun.organization_id == referred.id)
            .scalar())
    _reverse(db, earned.id, int(paid or 0), "referral_commission", f"reversal:referral:{referred.id}",
             f"reverses the commissions earned on {referred.id}: {why}")


def _masked_owner_email(db: Session, organization_id: str) -> str | None:
    row = (db.query(User.email)
           .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
           .filter(OrganizationMembership.organization_id == organization_id)
           .order_by(OrganizationMembership.created_at).first())
    if not row:
        return None
    local, _, domain = row[0].partition("@")
    return f"{local[:1]}***@{domain}"


def terms(db: Session, organization_id: str | None) -> dict:
    """The terms a referrer's link carries: theirs if they are a partner."""
    settings = get_settings()
    partner = partner_terms(db, organization_id)
    if partner is None:
        return {
            "friend_bonus": billing.from_micro(settings.referral_bonus_micro),
            "bonus_on": "first_deposit",
            "min_deposit": billing.from_micro(settings.referral_min_topup_micro),
            "revenue_share_percent": settings.referral_commission_bps / 100,
            "window_days": settings.referral_commission_days,
            "paid_usage_only": False,
        }
    signup = partner.signup_bonus_micro > 0
    return {
        "friend_bonus": billing.from_micro(partner.signup_bonus_micro if signup else settings.referral_bonus_micro),
        "bonus_on": "signup" if signup else "first_deposit",
        "min_deposit": None if signup else billing.from_micro(settings.referral_min_topup_micro),
        "revenue_share_percent": partner.commission_bps / 100,
        "window_days": partner.commission_days,
        "paid_usage_only": True,
    }


def terms_for_code(db: Session, code: str | None) -> dict:
    """What a referral link offers, for the invited visitor's banner. An
    unknown code reads as the public program: the answer never tells whether
    a code exists."""
    row = db.query(ReferralCode).filter_by(code=code.strip().lower()).first() if code else None
    return terms(db, row.organization_id if row else None)


def overview(db: Session, organization_id: str) -> dict:
    settings = get_settings()
    code = ensure_code(db, organization_id)
    link_terms = terms(db, organization_id)
    referred = (db.query(Organization).filter_by(referred_by_org_id=organization_id)
                .order_by(Organization.created_at.desc()).all())
    wallet = billing.get_or_create_wallet(db, organization_id)
    earned_micro = (db.query(WalletLedgerEntry)
                    .filter_by(wallet_id=wallet.id, type="referral_commission")
                    .with_entities(WalletLedgerEntry.amount_micro).all())
    total_earned = sum(a for (a,) in earned_micro)
    now = datetime.now(timezone.utc)
    items = []
    for org in referred:
        until = _aware(org.referral_commission_until)
        items.append({
            "email": _masked_owner_email(db, org.id),
            "joined_at": org.created_at.isoformat(),
            "status": ("activated" if org.referral_bonus_granted_at
                       else "signed up" if link_terms["bonus_on"] == "signup" else "pending first deposit"),
            "share_active": bool(until and now < until),
            "share_until": until.isoformat() if until and until < NO_END else None,
        })
    return {
        "code": code.code,
        "link": f"{settings.public_web_url}/dashboard?ref={code.code}",
        "terms": link_terms,
        "stats": {
            "referred": len(items),
            "activated": sum(1 for i in items if i["status"] == "activated"),
            "earned": billing.from_micro(total_earned),
        },
        "items": items,
    }
