"""Email + password signup (instant, no email step) and reset via one-use emailed links."""
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import abuse, attribution, ratelimit, referrals, team, verification
from .config import get_settings
from .db import get_db
from .emailer import send_password_link
from .errors import err
from .models import (ApiKey, AuthCode, DashboardSession, OAuthToken, Organization, OrganizationMembership,
                     PasswordLink, User, WalletAccount, WalletLedgerEntry)
from .security import generate_session_token, hash_api_key, hash_password

router = APIRouter(prefix="/v1/auth/password", tags=["auth"])


def create_workspace(db: Session, request: Request, user: User, name: str | None,
                     referral_code: str | None, signup_credit: bool = True,
                     first_touch: attribution.FirstTouch | None = None) -> Organization:
    """First workspace for a new user, with its wallet. The signup credit comes
    with it when the inbox is proven; an instant signup earns it on verification
    (verification.grant_signup_credit)."""
    ratelimit.check_signup(request)
    org = Organization(name=(name or "My workspace").strip()[:120] or "My workspace")
    attribution.record(org, first_touch)
    attribution.record_device(org, request.headers.get("user-agent"))
    db.add(org)
    db.flush()
    db.add(OrganizationMembership(user_id=user.id, organization_id=org.id, role="owner"))
    referrals.attach_referral(db, org, referral_code, user.email)
    settings = get_settings()
    promo = 0
    if signup_credit:
        promo = (settings.disposable_signup_credit_micro if abuse.is_disposable(user.email)
                 else settings.promotional_credit_micro)
    wallet = WalletAccount(organization_id=org.id, balance_micro=promo)
    db.add(wallet)
    db.flush()
    if promo > 0:
        db.add(WalletLedgerEntry(wallet_id=wallet.id, type="promotional_credit", amount_micro=promo,
                                balance_after_micro=promo, reference=verification.SIGNUP_EXPIRING_REF,
                                note=verification.SIGNUP_CREDIT_NOTE))
    return org


class Signup(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=200)
    organization_name: str | None = Field(default=None, max_length=120)
    referral_code: str | None = Field(default=None, max_length=32)
    first_touch: attribution.FirstTouch | None = None


@router.post("/signup")
def signup(body: Signup, request: Request, response: Response, db: Session = Depends(get_db)):
    """Create an account from an email and a password and sign it in at once.

    The account starts unverified and the workspace locked (no credit, no
    runs) until the owner proves the inbox from the dashboard or adds funds."""
    response.headers["Cache-Control"] = "no-store"
    email = body.email.lower()
    now = datetime.now(timezone.utc)
    if db.query(User).filter_by(email=email).first() is not None:
        raise err("account_exists", "An account already uses this email. Sign in, or use Forgot password to set a new one.")
    abuse.refuse_throwaway(email)
    user = User(email=email, password_hash=hash_password(body.password), email_unverified_at=now)
    db.add(user)
    db.flush()
    org = create_workspace(db, request, user, body.organization_name, body.referral_code, signup_credit=False,
                           first_touch=body.first_touch)
    token = generate_session_token()
    db.add(DashboardSession(user_id=user.id, organization_id=org.id, token_hash=hash_api_key(token),
                            expires_at=now+timedelta(days=30)))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise err("account_exists", "An account already uses this email. Sign in, or use Forgot password to set a new one.")
    return {"session_token": token, "created": True, "organization": {"id": org.id, "name": org.name},
            "email_verified": False,
            "note": "Verify your email from the dashboard (Send code) to unlock runs and the signup credit, "
                    "or add funds."}


class RequestLink(BaseModel):
    email: EmailStr
    purpose: Literal["signup", "reset"]
    referral_code: str | None = Field(default=None, max_length=32)


@router.post("/request-link")
def request_link(body: RequestLink, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    email = body.email.lower()
    settings = get_settings()
    now = datetime.now(timezone.utc)
    out = {"status": "sent", "message": "If this address is eligible, you’ll receive a link shortly. Check your inbox and spam folder."}
    if db.query(PasswordLink).filter(PasswordLink.email == email, PasswordLink.created_at > now-timedelta(seconds=60)).first():
        return out
    user = db.query(User).filter_by(email=email).first()
    if body.purpose == "reset" and user is None:
        return out
    purpose = "reset" if user else "signup"
    if user is None:
        abuse.refuse_throwaway(email)
    token = secrets.token_urlsafe(32)
    link = PasswordLink(email=email, token_hash=hash_api_key(token), purpose=purpose,
                        referral_code=body.referral_code, expires_at=now+timedelta(minutes=30))
    url = settings.public_web_url.rstrip("/") + "/dashboard#" + urlencode({"password_token": token, "password_action": purpose})
    db.add(link)
    if settings.resend_api_key:
        send_password_link(email, url, signup=purpose == "signup")
    elif settings.app_env == "production":
        raise err("email_not_configured", "Account emails are temporarily unavailable. Please try again later.")
    else:
        out["dev_link"] = url
    db.commit()
    return out


class CompletePassword(BaseModel):
    token: str = Field(min_length=43, max_length=128)
    password: str = Field(min_length=8, max_length=200)
    organization_name: str | None = Field(default=None, max_length=120)
    first_touch: attribution.FirstTouch | None = None


@router.post("/complete")
def complete(body: CompletePassword, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)
    link = db.query(PasswordLink).filter_by(token_hash=hash_api_key(body.token)).first()
    if not link:
        raise err("invalid_request", "This link is invalid or expired. Please request a new one.")
    claimed = db.execute(update(PasswordLink).where(PasswordLink.id == link.id,
        PasswordLink.consumed_at.is_(None), PasswordLink.expires_at > now
    ).values(consumed_at=now).execution_options(synchronize_session=False))
    if claimed.rowcount != 1:
        db.rollback()
        raise err("invalid_request", "This link is invalid or expired. Please request a new one.")
    user = db.query(User).filter_by(email=link.email).with_for_update().first()
    if user is None:
        if link.purpose != "signup":
            raise err("invalid_request", "Please request a new link.")
        abuse.refuse_throwaway(link.email)
        user = User(email=link.email)
        db.add(user)
        db.flush()
    user.password_hash = hash_password(body.password)
    membership = team.landing(db, user)
    created = membership is None
    if created:
        org = create_workspace(db, request, user, body.organization_name, link.referral_code,
                               first_touch=body.first_touch)
    else:
        org = db.get(Organization, membership.organization_id)
    verified_now = False
    if user.email_unverified_at is not None:
        if created or membership.role == team.OWNER:
            db.query(ApiKey).filter(ApiKey.organization_id == org.id, ApiKey.revoked_at.is_(None)).update(
                {"revoked_at": now}, synchronize_session=False)
        user.email_unverified_at = None
        verified_now = True
    db.query(PasswordLink).filter_by(email=user.email).update({"consumed_at": now}, synchronize_session=False)
    db.query(AuthCode).filter_by(email=user.email).update({"consumed_at": now}, synchronize_session=False)
    db.query(DashboardSession).filter_by(user_id=user.id).update({"revoked_at": now}, synchronize_session=False)
    db.query(OAuthToken).filter_by(user_id=user.id).update({"revoked_at": now}, synchronize_session=False)
    token = generate_session_token()
    db.add(DashboardSession(user_id=user.id, organization_id=org.id, token_hash=hash_api_key(token),
                            expires_at=now+timedelta(days=30)))
    db.commit()
    if verified_now and (created or membership.role == team.OWNER):
        verification.grant_signup_credit(db, org.id, user.email)
    elif created:
        referrals.grant_signup_bonus(db, org.id, user.email)
    return {"session_token": token, "created": created, "organization": {"id": org.id, "name": org.name}}
