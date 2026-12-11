"""The unverified-signup gate."""
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from . import abuse, billing, referrals
from .config import get_settings
from .errors import err
from .models import (ApiKey, DashboardSession, OAuthToken, Organization, OrganizationMembership, User,
                     WalletAccount, WalletLedgerEntry)

SIGNUP_CREDIT_NOTE = "signup credit"
SIGNUP_EXPIRING_REF = "signup_credit_expiring"
SIGNUP_CREDIT_EXPIRY = "promotional_credit_expiry"
SPEND = ("usage_charge", "subscription_charge", "model_charge")


def _unverified_owner(db: Session, organization_id: str) -> bool:
    return (db.query(User.id)
            .join(OrganizationMembership, OrganizationMembership.user_id == User.id)
            .filter(OrganizationMembership.organization_id == organization_id,
                    User.email_unverified_at.isnot(None))
            .first()) is not None


def _has_topped_up(db: Session, organization_id: str) -> bool:
    return (db.query(WalletLedgerEntry.id)
            .join(WalletAccount, WalletAccount.id == WalletLedgerEntry.wallet_id)
            .filter(WalletAccount.organization_id == organization_id, WalletLedgerEntry.type == "topup")
            .first()) is not None


def locked(db: Session, organization_id: str) -> bool:
    """True while a member's email is unproven and the workspace never paid."""
    return _unverified_owner(db, organization_id) and not _has_topped_up(db, organization_id)


def require_unlocked(db: Session, organization_id: str) -> None:
    if locked(db, organization_id):
        raise err("email_unverified",
                  "Verify your email to start running calls: open the dashboard "
                  f"({get_settings().public_web_url.rstrip('/')}/dashboard), click Send code and enter "
                  "the code we email you. Adding funds also unlocks the workspace.")


def prove_inbox(db: Session, user: User, organization_id: str | None) -> bool:
    """Clear the unverified mark on a proof of the inbox made outside the
    account: today a partner app that checked an emailed code (app/partner.py).
    As on verify-code, the password and every credential minted before the
    proof may belong to whoever registered the address first, so none of it
    survives, including the keys of organization_id. Returns whether the mark
    was set; the caller commits and grants the deferred signup credit."""
    if user.email_unverified_at is None:
        return False
    now = datetime.now(timezone.utc)
    user.password_hash = None
    user.email_unverified_at = None
    db.query(DashboardSession).filter_by(user_id=user.id).update({"revoked_at": now}, synchronize_session=False)
    db.query(OAuthToken).filter_by(user_id=user.id).update({"revoked_at": now}, synchronize_session=False)
    if organization_id is not None:
        db.query(ApiKey).filter(ApiKey.organization_id == organization_id, ApiKey.revoked_at.is_(None)) \
            .update({"revoked_at": now}, synchronize_session=False)
    return True


def signup_credit_micro(org, email: str) -> int:
    """Disposable and alias domains get the flat
    config.disposable_signup_credit_micro, never the ad credit."""
    settings = get_settings()
    if abuse.is_disposable(email):
        return settings.disposable_signup_credit_micro
    touch = (getattr(org, "first_touch", None) or {}) if org is not None else {}
    from_ad = (touch.get("utm_medium") or "").lower() == "paid_social" or (touch.get("landing") or "").startswith("/lp/")
    if from_ad and abuse.email_domain(email) not in abuse.FREE_MAIL:
        return max(settings.promotional_credit_micro, settings.ad_work_email_credit_micro)
    return settings.promotional_credit_micro


def grant_signup_credit(db: Session, organization_id: str, email: str) -> int:
    """Credit the signup bonus once per workspace; returns the micro-USD granted.
    A partner referral's bonus comes with it (referrals.grant_signup_bonus,
    which skips disposable domains). billing.credit commits the session."""
    amount = signup_credit_micro(db.get(Organization, organization_id), email)
    referrals.grant_signup_bonus(db, organization_id, email)
    if amount <= 0:
        return 0
    wallet = billing.get_or_create_wallet(db, organization_id)
    already = (db.query(WalletLedgerEntry.id)
               .filter(WalletLedgerEntry.wallet_id == wallet.id,
                       WalletLedgerEntry.type == "promotional_credit",
                       WalletLedgerEntry.note == SIGNUP_CREDIT_NOTE)
               .first())
    if already is not None:
        return 0
    billing.credit(db, wallet.id, amount, "promotional_credit", reference=SIGNUP_EXPIRING_REF, note=SIGNUP_CREDIT_NOTE)
    return amount


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _unused_signup_micro(db: Session, grant: WalletLedgerEntry, until: datetime) -> int:
    """What is left of a signup grant at `until`: it is the first money a new
    workspace has, so every charge after the grant counts against it first."""
    from sqlalchemy import func
    spent = -int(db.query(func.coalesce(func.sum(WalletLedgerEntry.amount_micro), 0)).filter(
        WalletLedgerEntry.wallet_id == grant.wallet_id, WalletLedgerEntry.type.in_(SPEND),
        WalletLedgerEntry.created_at >= grant.created_at, WalletLedgerEntry.created_at < until).scalar())
    return max(0, grant.amount_micro - spent)


def signup_credit_left(db: Session, wallet_id: str, now: datetime | None = None) -> dict | None:
    """The running signup credit, for the wallet view: what is left of it and
    when it expires. None when there is none, it is spent, or it has expired."""
    now = now or datetime.now(timezone.utc)
    grant = (db.query(WalletLedgerEntry).filter_by(wallet_id=wallet_id, type="promotional_credit",
                                                   reference=SIGNUP_EXPIRING_REF)
             .order_by(WalletLedgerEntry.created_at.desc()).first())
    if grant is None:
        return None
    ends = _aware(grant.created_at) + timedelta(days=get_settings().signup_credit_days)
    if ends <= now or db.query(WalletLedgerEntry.id).filter_by(type=SIGNUP_CREDIT_EXPIRY,
                                                                reference=_expiry_ref(grant.id)).first():
        return None
    left = _unused_signup_micro(db, grant, now)
    return {"amount_micro": left, "expires_at": ends} if left > 0 else None


def _expiry_ref(grant_id: str) -> str:
    return f"signup_expiry:{grant_id}"


def expire_signup_credits(db: Session, now: datetime | None = None) -> list[dict]:
    """Signup credit lasts config.signup_credit_days. For every grant past
    that: the charges since the grant count against it first, and the rest is
    taken back, never below a zero available balance (a held call still
    settles). One ledger entry per grant (zero when nothing was left) marks it
    done, written under the wallet lock, so sweeps running together expire a
    grant once."""
    now = now or datetime.now(timezone.utc)
    days = get_settings().signup_credit_days
    cutoff = now - timedelta(days=days)
    out = []
    for grant_id, wallet_id in [(g.id, g.wallet_id) for g in db.query(WalletLedgerEntry).filter(
            WalletLedgerEntry.type == "promotional_credit", WalletLedgerEntry.reference == SIGNUP_EXPIRING_REF,
            WalletLedgerEntry.created_at <= cutoff).all()]:
        reference = _expiry_ref(grant_id)
        if db.query(WalletLedgerEntry.id).filter_by(type=SIGNUP_CREDIT_EXPIRY, reference=reference).first():
            continue
        wallet = billing._locked(db, wallet_id)
        if db.query(WalletLedgerEntry.id).filter_by(type=SIGNUP_CREDIT_EXPIRY, reference=reference).first():
            db.commit()
            continue
        grant = db.get(WalletLedgerEntry, grant_id)
        take = max(0, min(_unused_signup_micro(db, grant, _aware(grant.created_at) + timedelta(days=days)),
                          billing.available_micro(wallet)))
        wallet.balance_micro -= take
        db.add(WalletLedgerEntry(wallet_id=wallet.id, type=SIGNUP_CREDIT_EXPIRY, amount_micro=-take,
                                 balance_after_micro=wallet.balance_micro, reference=reference,
                                 note=f"Unused signup credit, expired after {days} days"))
        db.commit()
        out.append({"wallet_id": wallet_id, "grant": grant_id, "expired_micro": take})
    return out
