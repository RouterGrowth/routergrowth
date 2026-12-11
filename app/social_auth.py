"""Google / GitHub dashboard sign-in, separate from the MCP OAuth server."""
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field, TypeAdapter
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import abuse, attribution, ratelimit, referrals, team, verification
from .config import get_settings
from .db import get_db
from .errors import err
from .models import (DashboardSession, Organization, OrganizationMembership,
                     SocialIdentity, SocialLoginAttempt, User, WalletAccount, WalletLedgerEntry)
from .security import generate_session_token, hash_api_key

router = APIRouter(prefix="/v1/auth/social", tags=["auth"])
PROVIDERS = {
    "google": ("https://accounts.google.com/o/oauth2/v2/auth", "https://oauth2.googleapis.com/token", "openid email profile"),
    "github": ("https://github.com/login/oauth/authorize", "https://github.com/login/oauth/access_token", "read:user user:email"),
}
COOKIE_PATH = "/v1/auth/social"


def challenge(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest()).rstrip(b"=").decode()


def credentials(provider: str):
    if provider not in PROVIDERS:
        raise err("invalid_request", "Unknown sign-in provider.")
    s = get_settings()
    return getattr(s, provider + "_client_id"), getattr(s, provider + "_client_secret")


def callback_url(provider: str) -> str:
    return get_settings().public_api_url.rstrip("/") + COOKIE_PATH + f"/{provider}/callback"


CONSENT_PATH = "/oauth/authorize?"


def safe_return_to(value: str | None) -> str | None:
    """Only the consent page on the dashboard origin may be a return target;
    anything else (another site, a bare path, control characters) falls back
    to the dashboard. The consent page revalidates its own query on load."""
    if value and value.startswith(CONSENT_PATH) and len(value) <= 4096 and "\n" not in value and "\r" not in value:
        return value
    return None


def finish_redirect(provider: str, return_to: str | None = None, **params):
    settings = get_settings()
    if safe_return_to(return_to):
        base = settings.public_web_url.rstrip("/") + return_to
    else:
        base = settings.public_web_url.rstrip("/") + "/dashboard"
    response = RedirectResponse(base + "#" + urlencode(params), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.delete_cookie("rg_social_" + provider, path=COOKIE_PATH)
    return response


@router.get("/providers")
def providers(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"providers": [p for p in PROVIDERS if all(credentials(p))]}


@router.get("/{provider}/start")
def start(provider: str, handoff_challenge: str = Query(pattern=r"^[A-Za-z0-9_-]{43}$"),
          referral_code: str | None = Query(default=None, max_length=32),
          return_to: str | None = Query(default=None, max_length=4096), db: Session = Depends(get_db)):
    return_to = safe_return_to(return_to)
    client_id, secret = credentials(provider)
    if not client_id or not secret:
        return finish_redirect(provider, return_to, social_error="unavailable")
    state, browser, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    db.add(SocialLoginAttempt(provider=provider, state_hash=hash_api_key(state),
                             browser_hash=hash_api_key(browser), verifier=verifier,
                             handoff_challenge=handoff_challenge, referral_code=referral_code,
                             return_to=return_to,
                             expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
    db.commit()
    params = dict(client_id=client_id, redirect_uri=callback_url(provider), response_type="code",
                  scope=PROVIDERS[provider][2], state=state, code_challenge=challenge(verifier),
                  code_challenge_method="S256")
    if provider == "google":
        params["prompt"] = "select_account"
    response = RedirectResponse(PROVIDERS[provider][0] + "?" + urlencode(params), status_code=303)
    response.set_cookie("rg_social_" + provider, browser, max_age=600, httponly=True,
                        secure=get_settings().public_api_url.startswith("https://"),
                        samesite="lax", path=COOKIE_PATH)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def provider_identity(provider: str, code: str, verifier: str) -> dict:
    """Use authenticated provider APIs; never trust client-supplied identity claims."""
    client_id, secret = credentials(provider)
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        token = client.post(PROVIDERS[provider][1], headers={"Accept": "application/json"}, data={
            "client_id": client_id, "client_secret": secret, "code": code,
            "redirect_uri": callback_url(provider), "grant_type": "authorization_code", "code_verifier": verifier,
        })
        token.raise_for_status()
        access_token = token.json().get("access_token")
        if not access_token:
            raise ValueError("No access token")
        headers = {"Authorization": "Bearer " + access_token, "Accept": "application/json"}
        if provider == "google":
            res = client.get("https://openidconnect.googleapis.com/v1/userinfo", headers=headers)
            res.raise_for_status()
            profile = res.json()
            if profile.get("email_verified") is not True or not profile.get("sub"):
                raise ValueError("Unverified identity")
            email = str(TypeAdapter(EmailStr).validate_python(profile.get("email"))).lower()
            authoritative = email.endswith("@gmail.com") or bool(profile.get("hd"))
            return dict(subject=str(profile["sub"]), email=email, name=profile.get("name") or "My workspace",
                        authoritative_email=authoritative)
        res = client.get("https://api.github.com/user", headers=headers)
        res.raise_for_status()
        profile = res.json()
        res = client.get("https://api.github.com/user/emails", headers=headers)
        res.raise_for_status()
        email = next((e["email"] for e in res.json() if e.get("primary") is True and e.get("verified") is True), None)
        if not email or not profile.get("id"):
            raise ValueError("No verified primary email")
        return dict(subject=str(profile["id"]), email=str(TypeAdapter(EmailStr).validate_python(email)).lower(),
                    name=profile.get("name") or profile.get("login") or "My workspace", authoritative_email=True)


@router.get("/{provider}/callback")
def callback(provider: str, request: Request, state: str = "", code: str = "", error: str = "",
             db: Session = Depends(get_db)):
    credentials(provider)
    now = datetime.now(timezone.utc)
    attempt = db.query(SocialLoginAttempt).filter_by(provider=provider, state_hash=hash_api_key(state)).first()
    cookie = request.cookies.get("rg_social_" + provider, "")
    if not attempt or not cookie or not hmac.compare_digest(attempt.browser_hash, hash_api_key(cookie)):
        return finish_redirect(provider, attempt.return_to if attempt else None, social_error="invalid_state")
    return_to = attempt.return_to
    claimed = db.execute(update(SocialLoginAttempt).where(
        SocialLoginAttempt.id == attempt.id, SocialLoginAttempt.callback_at.is_(None),
        SocialLoginAttempt.expires_at > now).values(callback_at=now).execution_options(synchronize_session=False))
    db.commit()
    if claimed.rowcount != 1:
        return finish_redirect(provider, return_to, social_error="expired")
    if error or not code:
        return finish_redirect(provider, return_to, social_error="cancelled")
    try:
        identity = provider_identity(provider, code, attempt.verifier)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return finish_redirect(provider, return_to, social_error="provider_failed")
    for field, value in identity.items():
        setattr(attempt, field, value)
    ticket = secrets.token_urlsafe(32)
    attempt.ticket_hash = hash_api_key(ticket)
    attempt.expires_at = now + timedelta(minutes=2)
    attempt.verifier = ""
    db.commit()
    return finish_redirect(provider, return_to, social_ticket=ticket)


class ExchangeBody(BaseModel):
    ticket: str = Field(min_length=43, max_length=128)
    verifier: str = Field(min_length=43, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    first_touch: attribution.FirstTouch | None = None


@router.post("/exchange")
def exchange(body: ExchangeBody, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)
    attempt = db.query(SocialLoginAttempt).filter_by(ticket_hash=hash_api_key(body.ticket)).first()
    if not attempt or not attempt.subject or not hmac.compare_digest(attempt.handoff_challenge, challenge(body.verifier)):
        raise err("invalid_request", "This sign-in is invalid. Please start again.")
    claimed = db.execute(update(SocialLoginAttempt).where(
        SocialLoginAttempt.id == attempt.id, SocialLoginAttempt.consumed_at.is_(None),
        SocialLoginAttempt.expires_at > now).values(consumed_at=now).execution_options(synchronize_session=False))
    if claimed.rowcount != 1:
        db.rollback()
        raise err("invalid_request", "This sign-in has expired or was already used. Please start again.")
    identity = db.query(SocialIdentity).filter_by(provider=attempt.provider, subject=attempt.subject).first()
    user = db.get(User, identity.user_id) if identity else db.query(User).filter_by(email=attempt.email).first()
    if not identity and not attempt.authoritative_email:
        db.rollback()
        raise err("invalid_request", "Use your email code for this address, or sign in with a Gmail or Google Workspace account.")
    if not identity and user is not None and user.email_unverified_at is not None:
        db.rollback()
        raise err("invalid_request", "This email has a password account. Sign in with your password, or use Forgot password to confirm the address first.")
    if user is None:
        abuse.refuse_throwaway(attempt.email)
        user = User(email=attempt.email)
        db.add(user)
        db.flush()
    if not identity:
        db.add(SocialIdentity(provider=attempt.provider, subject=attempt.subject, user_id=user.id))
    membership = team.landing(db, user)
    if membership is None:
        membership = team.join_invited(db, user)
    created = membership is None
    if created:
        ratelimit.check_signup(request)
        org = Organization(name=(attempt.name or "My workspace")[:120])
        attribution.record(org, body.first_touch)
        attribution.record_device(org, request.headers.get("user-agent"))
        db.add(org)
        db.flush()
        db.add(OrganizationMembership(user_id=user.id, organization_id=org.id, role="owner"))
        referrals.attach_referral(db, org, attempt.referral_code, user.email)
        promo = verification.signup_credit_micro(org, user.email)
        wallet = WalletAccount(organization_id=org.id, balance_micro=promo)
        db.add(wallet)
        db.flush()
        if promo > 0:
            db.add(WalletLedgerEntry(wallet_id=wallet.id, type="promotional_credit", amount_micro=promo,
                                    balance_after_micro=promo, reference=verification.SIGNUP_EXPIRING_REF, note="signup credit"))
    else:
        org = db.get(Organization, membership.organization_id)
    token = generate_session_token()
    db.add(DashboardSession(user_id=user.id, organization_id=org.id, token_hash=hash_api_key(token),
                            expires_at=now + timedelta(days=30)))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise err("invalid_request", "Another sign-in completed first. Please sign in again.")
    if created:
        referrals.grant_signup_bonus(db, org.id, user.email)
    return {"session_token": token, "created": created, "organization": {"id": org.id, "name": org.name}}
