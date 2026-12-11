from typing import Literal
from decimal import Decimal
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Session

from sqlalchemy.exc import IntegrityError

from .. import (abuse, access, app_requests, attribution, billing, team, chat_access, discover as discover_mod, endpoints as endpoints_mod, events as events_mod, features, first_run,
                guards, leadfinder, model_usage, onboarding, history as history_mod, metrics, pacing, pay_links, plans, pricing, provider_budget, ratelimit, referrals, review_rewards, stripe_gateway,
                tables as tables_mod, verification, watch as watch_mod, webhooks as webhooks_mod, whitelabel, worker, x402)
from ..adapters import (is_live, is_verified, verified_platforms, wired_capabilities,
                        wired_platforms, wired_pricing)
from ..catalog import CAPABILITIES, PROVIDERS, effective_status, listed_capabilities, provider_status, wired_providers
from ..config import get_settings
from ..db import get_db
from ..errors import ApiError, err
from ..executor import create_run
from ..usage_guidance import capability_hints, next_steps, run_hints
from ..emailer import send_signin_code, send_verification_email
from ..models import (ApiKey, ApiRun, AuthCode, DashboardSession, IdempotencyRecord, OAuthClient,
                      OAuthToken, Organization, OrganizationMembership, OrganizationResource, User,
                      WalletLedgerEntry, Watch, WebhookDelivery, WebhookEndpoint)
from ..security import (AuthContext, first_party_clients, generate_api_key, generate_session_token,
                        get_auth, hash_password, verify_password, hash_api_key, key_parts,
                        own_app, require_session, return_base, session_or_own_app_user)

router = APIRouter(prefix="/v1")



def money(micro: int | None) -> str | None:
    return billing.from_micro(micro) if micro is not None else None


def _offer_payload(slug: str, o: dict, db: Session | None, markup_bps: int | None = None) -> dict:
    provider = PROVIDERS[o["provider"]]
    bps = markup_bps or pricing.SHOWN_MARKUP_BPS
    ws = lambda micro: pricing.at_workspace_markup(int(micro), bps)
    wired = slug in wired_capabilities(o["provider"])
    live_mode = get_settings().enable_live_providers
    executable = provider["status"] != "planned" and (not live_mode or is_live(o["provider"], slug))
    spent = executable and db is not None and provider_budget.exhausted(db, o["provider"])
    if wired:
        note = ("adapter verified against the live provider" if is_verified(o["provider"], slug)
                else "provisional: adapter not yet verified against the live provider")
    else:
        note = "placeholder until this provider's adapter and terms exist"
    payload = {
        "provider": o["provider"],
        "mode": provider["mode"],
        "provider_status": provider_status(o["provider"]),
        "executable": executable and not spent,
        **({"unavailable_reason": provider_budget.spent_note(o["provider"])} if spent else {}),
        "wired": wired,
        "verified": is_verified(o["provider"], slug),
        "platforms": wired_platforms(o["provider"], slug),
        "verified_platforms": verified_platforms(o["provider"], slug),
        "price": {"amount": money(ws(o["price_micro"])), "currency": "USD", "note": note},
        "health": metrics.health(db, o["provider"], capability=slug) if (db is not None and wired) else metrics.unknown_health(),
    }
    rates = wired_pricing(o["provider"], slug) if wired else None
    if rates:
        if "by_platform" in rates:
            rows = rates["by_platform"]
            payload["pricing"] = {"currency": "USD", "by_platform": {
                k: {"base": money(ws(v["base"])), "per_result": money(ws(v["per_result"])),
                    **({"minimum": money(ws(v["minimum"]))} if v.get("minimum") else {})}
                for k, v in rows.items()}}
            one = ws(min(max(v.get("minimum") or 0, v["base"] + v["per_result"]) for v in rows.values()))
            payload["price"]["amount"] = money(one)
            payload["price"]["note"] = (f"from ${money(one)}: varies by platform, see pricing.by_platform; "
                                        f"the quote is max(minimum, base + per_result x limit), and run refuses it above max_cost"
                                        + ("" if payload["verified"] else f"; {note}"))
        else:
            payload["pricing"] = {"currency": "USD", "base": money(ws(rates["base"])),
                                  "per_result": money(ws(rates["per_result"])),
                                  "default_limit": rates.get("default_limit")}
            if rates.get("per_result"):
                payload["price"]["note"] = (f"{note}; the quote is base + per_result x limit "
                                            f"(default limit {rates.get('default_limit') or 1})")
    return payload


def capability_payload(slug: str, db: Session | None = None, markup_bps: int | None = None) -> dict:
    cap = CAPABILITIES[slug]
    bps = markup_bps or pricing.SHOWN_MARKUP_BPS
    offers = [_offer_payload(slug, o, db, markup_bps) for o in cap["offers"]]
    funded = [o for o in offers if o["mode"] != "customer_byok"]
    prices = ([Decimal(o["price"]["amount"]) for o in funded if o["executable"]]
              or [Decimal(o["price"]["amount"]) for o in funded])
    platforms = sorted({p for o in offers for p in o["platforms"]})
    from ..routing import mock_fallback
    simulated = not get_settings().enable_live_providers or mock_fallback(slug)
    return {
        "capability": slug,
        "title": cap.get("title"),
        "category": cap["category"],
        "status": effective_status(slug),
        "simulated": simulated,
        "sandbox": simulated,
        "description": cap["summary"],
        "input_schema": pricing.schema_at_markup(cap["input_schema"], bps),
        "output_fields": cap["output_fields"],
        "billing": {**cap["billing"], **({"note": pricing.note_at_markup(cap["billing"]["note"], bps)}
                                         if cap["billing"].get("note") else {})},
        "providers": [o["provider"] for o in cap["offers"]],
        "live_providers": wired_providers(slug),
        "platforms": platforms,
        "offers": offers,
        "starting_price": {"amount": str(min(prices)), "currency": "USD"} if prices else None,
        "waterfall": waterfall_payload(slug, offers, bps),
        "hints": capability_hints(slug),
    }


def _default_call_micro(slug: str, provider: str, platform: str | None = None) -> int:
    """The list price of one call at the capability's default input on this
    provider: base + per_result x the default limit, max(minimum, ...), on the
    platform given or the dearest one; never under the offer's catalog price."""
    offer = next(o for o in CAPABILITIES[slug]["offers"] if o["provider"] == provider)
    rates = wired_pricing(provider, slug) if slug in wired_capabilities(provider) else None
    if not rates:
        return offer["price_micro"]
    limit = (CAPABILITIES[slug]["input_schema"].get("properties", {}).get("limit") or {}).get("default")
    if "by_platform" in rates:
        rows = rates["by_platform"]
        rows = [rows[platform]] if platform in rows else [] if platform else list(rows.values())
    else:
        rows, limit = [rates], rates.get("default_limit") or limit
    calls = [max(r.get("minimum") or 0, r["base"] + r["per_result"] * ((limit or 1) + r.get("extra_rows", 0)))
             for r in rows]
    return max([offer["price_micro"], *calls])


def waterfall_payload(slug: str, offers: list[dict], markup_bps: int = pricing.SHOWN_MARKUP_BPS) -> dict | None:
    """The providers a default run tries in order, and the max_cost that lets
    every one of them try a call at the default input. A cap at the starting
    price leaves only the first provider, so a miss there ends the run; this
    is the cap for quality."""
    from ..routing import attempts, full_waterfall, rank
    try:
        ranked = [c.provider for c in rank(slug, "best_value", None)]
    except ApiError:
        return None
    served = {o["provider"]: o["platforms"] for o in offers}
    ranked = [p for p in ranked if p in served]
    paused = {o["provider"]: o["unavailable_reason"] for o in offers if o.get("unavailable_reason")}
    usable = [p for p in ranked if p not in paused]
    order = (usable or ranked)[:attempts(slug)]
    skipped = [{"provider": p, "reason": paused[p]} for p in ranked if p in paused] if usable else []
    if not order:
        return None
    ws = lambda micro: money(pricing.at_workspace_markup(micro, markup_bps))
    cap_for_all = {"amount": ws(max(_default_call_micro(slug, p) for p in order)), "currency": "USD"}
    platforms = sorted({pl for p in order for pl in served[p]})
    if platforms and any("by_platform" in (wired_pricing(p, slug) or {}) for p in order if slug in wired_capabilities(p)):
        cap_for_all["by_platform"] = {
            platform: ws(max(_default_call_micro(slug, p, platform) for p in order
                             if platform in served[p] or not served[p]))
            for platform in platforms}
    free_miss = not CAPABILITIES[slug]["billing"].get("bill_on_no_match")
    note = ("A miss is not charged: with max_cost at max_cost_for_all, each provider in turn tries until one "
            "finds, and you pay that one provider's price only when it finds."
            if free_miss else
            "Each provider in turn tries until one answers; max_cost_for_all lets every one of them run.")
    if full_waterfall(slug):
        note += (" Every live provider tries on this capability: a provider you pin is tried first and the rest "
                 "follow, and a max_cost under max_cost_for_all is raised to it, so the most a found result "
                 "costs is max_cost_for_all.")
    unit = CAPABILITIES[slug]["billing"].get("unit", "")
    if unit.startswith("per_result") or unit in ("per_search", "per_page"):
        note += " max_cost_for_all covers a call at the default limit; a larger limit quotes more."
    if "by_platform" in cap_for_all:
        note += (" The price depends on the platform: max_cost_for_all.by_platform gives each one's cap, "
                 "and the amount covers the dearest.")
    return {"providers": order,
            **({"skipped": skipped} if skipped else {}),
            "max_cost_for_all": cap_for_all,
            "runs_every_provider": full_waterfall(slug),
            "note": note}


TERMINAL = {"succeeded", "no_match", "failed", "timed_out", "cancelled", "blocked"}


def run_payload(run: ApiRun, include_result: bool = True) -> dict:
    body = {
        "run_id": run.id,
        "status": run.status,
        "done": run.status in TERMINAL,
        "stoppable": run.status == "queued",
        "poll_url": f"/v1/runs/{run.id}",
        "kind": "endpoint" if run.endpoint else "capability",
        "capability": run.capability,
        "client": run.client or None,
        "endpoint": run.endpoint,
        "provider": run.provider,
        "routing_reason": run.routing_reason,
        "simulated": (not get_settings().enable_live_providers
                      or any(a.cost_source == "simulated" for a in run.attempts)),
        "billing": {
            "currency": "USD",
            "quoted": money(run.quoted_micro),
            "charged": money(run.charged_micro),
            "platform_funded": run.platform_funded,
        },
        "timing": {"duration_ms": run.duration_ms},
        "attempts": [
            {"provider": a.provider, "outcome": a.outcome,
             "duration_ms": a.duration_ms, "detail": a.detail}
            for a in sorted(run.attempts, key=lambda a: a.created_at)
        ],
        "request_id": run.request_id,
        "created_at": run.created_at.isoformat(),
    }
    if (run.routing_opts or {}).get("skipped"):
        body["skipped"] = run.routing_opts["skipped"]
    cov = watch_mod.coverage(run)
    if cov:
        body["coverage"] = cov
    hints = run_hints(run)
    if hints:
        body["hints"] = hints
    if (run.routing_reason or "").startswith("repeat of "):
        body["repeat_of"] = run.routing_reason[len("repeat of "):].split(":")[0]
    if include_result:
        if run.result is not None:
            body["result"] = run.result
        steps = next_steps(run)
        if steps:
            body["next_steps"] = steps
    if run.error_code:
        body["error"] = {"code": run.error_code, "message": run.error_message}
    if run.status == "blocked":
        control, manage = OUTBOUND_CONTROLS.get(run.error_code) or (
            guards.CONTROLS.get(run.error_code, run.error_code), "/v1/spend-guard")
        body["controls"] = [{"control": control, "manage": manage}]
    opts = run.routing_opts or {}
    if opts.get("known_source"):
        body["source"] = {**opts["known_source"], "note": "Answered from your table for free; "
                                                          "pass routing.fresh=true to buy it again."}
    if opts.get("table_outcome"):
        body["table"] = opts["table_outcome"]
    return body


OUTBOUND_CONTROLS = {"suppressed": ("suppression_list", "/v1/suppressions"),
                     "opted_out": ("privacy_opt_out", "/privacy#people-in-lookup-results"),
                     "repeat_touch": ("repeat_touch_guard", "/v1/outbound-guard"),
                     "paced": (pacing.CONTROL, pacing.MANAGE)}



class SignupRequest(BaseModel):
    email: EmailStr
    organization_name: str = Field(min_length=1, max_length=120)


@router.post("/dev/signup", tags=["dev"], include_in_schema=False)
def dev_signup(body: SignupRequest, db: Session = Depends(get_db)):
    """Development onboarding: user + organization + promo credit + first test key.

    The raw API key is returned exactly once and stored only as a hash.

    Sandbox only: in production this route is closed, because it would mint
    promotional credit for anyone with an email string, and live providers
    turn that credit into real data.
    """
    settings = get_settings()
    if settings.app_env == "production":
        raise err("forbidden",
                  "Self-serve signup on production goes through the dashboard "
                  "(https://www.routergrowth.com/dashboard): Google, GitHub or an email and password. "
                  "Mint a key there under Settings > API keys.")
    user = db.query(User).filter_by(email=body.email).first()
    if user is None:
        user = User(email=body.email)
        db.add(user)
    org = Organization(name=body.organization_name)
    db.add(org)
    db.flush()
    db.add(OrganizationMembership(organization_id=org.id, user_id=user.id, role="owner"))
    raw_key = generate_api_key("test")
    env, prefix, suffix = key_parts(raw_key)
    key = ApiKey(organization_id=org.id, environment=env, key_prefix=prefix,
                 key_hash=hash_api_key(raw_key), display_suffix=suffix, name="default test key")
    db.add(key)
    db.commit()
    wallet = billing.get_or_create_wallet(db, org.id)
    if settings.promotional_credit_micro > 0:
        billing.credit(db, wallet.id, settings.promotional_credit_micro, "promotional_credit",
                       reference=verification.SIGNUP_EXPIRING_REF, note="signup credit")
    return {
        "organization_id": org.id,
        "user_id": user.id,
        "api_key": raw_key,
        "api_key_id": key.id,
        "note": "Store this key now: it is shown only once.",
        "promotional_credit": {"amount": money(settings.promotional_credit_micro), "currency": "USD"},
    }




import hashlib as _hashlib
import hmac as _hmac
import secrets as _secrets
from datetime import timedelta


def _code_hash(email: str, code: str) -> str:
    secret = get_settings().api_key_hash_secret.encode()
    return _hmac.new(secret, f"{email.lower()}:{code}".encode(), _hashlib.sha256).hexdigest()


class RequestCodeBody(BaseModel):
    email: EmailStr


@router.post("/auth/request-code", tags=["auth"])
def request_code(body: RequestCodeBody, db: Session = Depends(get_db)):
    """Email a six-digit, single-use sign-in code (10-minute expiry).

    In non-production environments without email configured, the code is
    returned in the response under dev_code, clearly labeled.
    """
    email = body.email.lower()
    if db.query(User.id).filter_by(email=email).first() is None:
        abuse.refuse_throwaway(email)
    return _issue_code(db, email, send_signin_code)


CODE_LIMITS_PER_EMAIL = ((1, 60), (5, 3600), (20, 86_400))


def _lock_email(db: Session, email: str) -> None:
    """Serialize code issuance per address on Postgres, so parallel requests
    cannot all read "no recent code" before any of them writes one."""
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"auth_code:{email}"})


def _issue_code(db: Session, email: str, send) -> dict:
    """Store and email a six-digit, single-use code (10 minutes), within the
    per-address caps above."""
    now = datetime.now(timezone.utc)
    _lock_email(db, email)
    for limit, window in CODE_LIMITS_PER_EMAIL:
        sent = (db.query(func.count(AuthCode.id))
                .filter(AuthCode.email == email, AuthCode.created_at >= now - timedelta(seconds=window),
                        (AuthCode.consumed_at.is_(None)) | (AuthCode.attempts >= MAX_CODE_ATTEMPTS))
                .scalar())
        if sent >= limit:
            db.rollback()
            if window <= 60:
                raise err("rate_limited", "A code was just sent. Check your inbox, or retry in a minute.")
            raise err("rate_limited", "Too many sign-in codes were requested for this address. "
                                      "Use the last code you received, or try again later.")
    code = f"{_secrets.randbelow(1_000_000):06d}"
    db.add(AuthCode(email=email, code_hash=_code_hash(email, code),
                    expires_at=now + timedelta(minutes=10)))
    db.commit()
    settings = get_settings()
    if settings.resend_api_key:
        send(email, code)
        return {"status": "sent"}
    if settings.app_env == "production":
        raise err("email_not_configured", "Email sign-in is not enabled yet on this environment.")
    return {"status": "sent", "dev_code": code,
            "note": "Development environment without email configured; this field never appears in production."}


class VerifyCodeBody(BaseModel):
    email: EmailStr
    code: str = Field(min_length=6, max_length=6)
    organization_name: str | None = Field(default=None, max_length=120)
    referral_code: str | None = Field(default=None, max_length=32)


MAX_CODE_ATTEMPTS = 5


def _check_code(db: Session, email: str, code: str) -> list:
    """Raise code_invalid unless `code` matches an open code for the email;
    return the open codes for the caller to spend on success."""
    now = datetime.now(timezone.utc)
    open_codes = (db.query(AuthCode)
                  .filter(AuthCode.email == email, AuthCode.consumed_at.is_(None))
                  .order_by(AuthCode.created_at.desc()).limit(10).all())
    live = [c for c in open_codes if _aware(c.expires_at) >= now and c.attempts < MAX_CODE_ATTEMPTS]
    if not live:
        raise err("code_invalid", "That code is expired or unknown. Request a new one.")
    expected = _code_hash(email, code)
    match = next((c for c in live if _hmac.compare_digest(c.code_hash, expected)), None)
    if match is None:
        for c in live:
            c.attempts += 1
            if c.attempts >= MAX_CODE_ATTEMPTS:
                c.consumed_at = now
        db.commit()
        raise err("code_invalid", "That code doesn't match. Check the digits and try again.")
    return open_codes


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@router.post("/auth/verify-code", tags=["auth"])
def verify_code(body: VerifyCodeBody, request: Request, db: Session = Depends(get_db)):
    """Trade a valid code for a dashboard session token (rg_sess_…, 30 days).

    First sign-in creates the user and (given organization_name) their
    organization with the promotional credit. Sign-in NEVER mints an API key:
    keys exist only when the user explicitly creates one. The session token
    authenticates the dashboard and is stored only as an HMAC.

    Every unexpired, unconsumed code for the email is a candidate, not only
    the newest: a third party requesting a code for someone else's address
    must not invalidate the code that person is holding. A wrong guess counts
    against every candidate, so the guess budget stays 5 per code.
    """
    email = body.email.lower()
    now = datetime.now(timezone.utc)
    open_codes = _check_code(db, email, body.code)
    user = db.query(User).filter_by(email=email).first()
    membership = None
    if user is not None:
        membership = team.landing(db, user)
    invited = membership is None and team.has_pending_invite(db, email)
    if membership is None and not invited and not body.organization_name:
        db.rollback()
        raise err("org_name_required", "First sign-in: send organization_name to create your workspace.")
    for c in open_codes:
        c.consumed_at = now
    verified_now = user is not None and user.email_unverified_at is not None
    if verified_now:
        user.password_hash = None
        user.email_unverified_at = None
        db.query(DashboardSession).filter_by(user_id=user.id).update({"revoked_at": now}, synchronize_session=False)
        db.query(OAuthToken).filter_by(user_id=user.id).update({"revoked_at": now}, synchronize_session=False)
        if membership is not None and membership.role == team.OWNER:
            db.query(ApiKey).filter(ApiKey.organization_id == membership.organization_id,
                                    ApiKey.revoked_at.is_(None)).update({"revoked_at": now}, synchronize_session=False)

    if user is None:
        abuse.refuse_throwaway(email)
        user = User(email=email)
        db.add(user)
        db.flush()
    created = False
    promo = None
    promo_note = None
    if membership is None and invited:
        membership = team.join_invited(db, user)
    if membership is not None:
        org = db.get(Organization, membership.organization_id)
    else:
        ratelimit.check_signup(request)
        org = Organization(name=body.organization_name)
        attribution.record_device(org, request.headers.get("user-agent"))
        db.add(org)
        db.flush()
        db.add(OrganizationMembership(organization_id=org.id, user_id=user.id, role="owner"))
        referrals.attach_referral(db, org, body.referral_code, email)
        created = True
    token = generate_session_token()
    db.add(DashboardSession(user_id=user.id, organization_id=org.id,
                            token_hash=hash_api_key(token),
                            expires_at=now + timedelta(days=30)))
    db.commit()
    if verified_now and not created and membership is not None and membership.role == team.OWNER:
        granted = verification.grant_signup_credit(db, org.id, email)
        if granted:
            promo = {"amount": money(granted), "currency": "USD"}
    if created:
        settings = get_settings()
        wallet = billing.get_or_create_wallet(db, org.id)
        amount = verification.signup_credit_micro(org, email)
        if amount > 0:
            billing.credit(db, wallet.id, amount, "promotional_credit",
                           reference=verification.SIGNUP_EXPIRING_REF, note="signup credit")
        promo = {"amount": money(amount), "currency": "USD"}
        referrals.grant_signup_bonus(db, org.id, email)
        if abuse.is_disposable(email):
            promo_note = ("Top up to run more live calls.")
    out = {"session_token": token,
           "organization": {"id": org.id, "name": org.name},
           "created": created,
           "note": "Dashboard session, valid 30 days. Create API keys from the keys page."}
    if promo:
        out["promotional_credit"] = promo
    if promo_note:
        out["promotional_credit_note"] = promo_note
    return out


class ModelUsageLine(BaseModel):
    model: str = Field(min_length=1, max_length=100)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0


class ModelUsageBody(BaseModel):
    reference: str = Field(min_length=1, max_length=200)
    lines: list[ModelUsageLine] = Field(min_length=1, max_length=20)
    note: str | None = Field(default=None, max_length=200)
    source: Literal["chat", "draft"] = "chat"
    quote: bool = False


@router.post("/usage/model", tags=["billing"], include_in_schema=False)
def book_model_usage(body: ModelUsageBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """RouterGrowth's own chat books the agent model's tokens for one turn:
    Anthropic's price for them times the workspace's markup, debited from the
    wallet (app/model_usage.py). First-party apps only; the price is ours."""
    if auth.oauth_token is None or auth.oauth_token.client_id not in first_party_clients():
        raise err("forbidden", "Only RouterGrowth's own apps book model usage.")
    lines = [line.model_dump() for line in body.lines]
    if body.quote:
        q = model_usage.quote(db, auth.organization.id, lines)
        left = q["daily_left_micro"]
        return {"reference": body.reference, "quote": True, "charged": money(q["charged_micro"]), "currency": "USD",
                "available": money(q["available_micro"]), "unlimited": q["unlimited"],
                "daily_remaining": None if left is None else money(left)}
    out = model_usage.charge(db, auth.organization.id, body.reference, lines, body.note, source=body.source)
    wallet = billing.get_or_create_wallet(db, auth.organization.id)
    return {"reference": out["reference"], "charged": money(out["charged_micro"]),
            "uncharged": money(out["uncharged_micro"]), "currency": "USD", "duplicate": out["duplicate"],
            "balance": money(wallet.balance_micro), "available": money(billing.available_micro(wallet))}


class ReplyItem(BaseModel):
    id: str = Field(min_length=1, max_length=400)
    message: str = Field(min_length=1, max_length=5000)
    channel: str | None = Field(default=None, max_length=20)
    from_: str | None = Field(default=None, alias="from", max_length=300)
    headline: str | None = Field(default=None, max_length=500)
    subject: str | None = Field(default=None, max_length=500)


class ReplyCategory(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)


class RepliesJudgeBody(BaseModel):
    replies: list[ReplyItem] = Field(min_length=1, max_length=25)
    categories: list[ReplyCategory] | None = Field(default=None, max_length=12)


@router.post("/replies/judge", tags=["billing"], include_in_schema=False)
def judge_replies(body: RepliesJudgeBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """RouterGrowth's own app sorts outreach replies by how warm they read (app/replies.py):
    Jev labels each one hot, warm, later, no or other with its probabilities, or with one of
    the categories the workspace sends, and its tokens are billed like the chat's model.
    First-party apps only."""
    if auth.oauth_token is None or auth.oauth_token.client_id not in first_party_clients():
        raise err("forbidden", "Only RouterGrowth's own apps read replies this way.")
    org = auth.organization.id
    wallet = billing.get_or_create_wallet(db, org)
    if not billing.unlimited(org) and billing.available_micro(wallet) <= 0:
        raise err("insufficient_balance", "Your wallet is empty: add funds to have the replies read.")
    stop = guards.model_stop(db, org)
    if stop:
        raise err("budget_exceeded", stop, {"control": "daily_spend_guard"})
    from .. import replies as replies_mod
    if body.categories is not None:
        replies_mod.question_for([c.model_dump() for c in body.categories])
    out = replies_mod.judge([{**r.model_dump(exclude={"from_"}), "from": r.from_} for r in body.replies],
                            [c.model_dump() for c in body.categories] if body.categories is not None else None)
    charged_micro = 0
    if out["input_tokens"] > 0:
        booked = model_usage.charge(db, org, f"replies:{uuid.uuid4().hex}",
                                    [{"model": out["model"], "input_tokens": out["input_tokens"]}],
                                    "RouterGrowth app: hot leads, replies read by Jev", source="replies")
        charged_micro = booked["charged_micro"]
    return {"items": out["items"], "model": out["model"], "criteria": out["criteria"],
            "charged": money(charged_micro), "currency": "USD"}


@router.get("/chat/access", tags=["billing"], include_in_schema=False)
def chat_access_now(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """RouterGrowth's own chat asks before each turn: a monthly plan (after the
    trial, when the plan rule is on) and money in the wallet (chat_access.py)."""
    if auth.oauth_token is None or auth.oauth_token.client_id not in first_party_clients():
        raise err("forbidden", "Only RouterGrowth's own apps ask for chat access.")
    out = chat_access.access(db, auth.organization)
    return {**{k: v for k, v in out.items() if k != "available_micro"}, "available": money(out["available_micro"])}


class ConfirmEmailBody(BaseModel):
    code: str = Field(min_length=6, max_length=6)


@router.post("/auth/verify-email/send", tags=["auth"])
def send_verification_code(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Email a six-digit code to the signed-in account's own address (instant
    signups start unverified). A dashboard session, or RouterGrowth's own chat
    for the person signed into it."""
    user = db.get(User, session_or_own_app_user(auth, "Verifying your email"))
    if user.email_unverified_at is None:
        return {"status": "already_verified"}
    return _issue_code(db, user.email, send_verification_email)


@router.post("/auth/verify-email/confirm", tags=["auth"])
def confirm_email(body: ConfirmEmailBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Prove the inbox with the emailed code: unlocks runs and grants the
    signup credit. Holding this session and reading the inbox makes the caller
    the owner, so unlike a proof from outside (verify-code, reset link) nothing
    minted by this session is revoked."""
    user = db.get(User, session_or_own_app_user(auth, "Verifying your email"))
    out = {"email_verified": True}
    if user.email_unverified_at is None:
        return out
    now = datetime.now(timezone.utc)
    for c in _check_code(db, user.email, body.code):
        c.consumed_at = now
    user.email_unverified_at = None
    db.commit()
    granted = verification.grant_signup_credit(db, auth.organization.id, user.email)
    if granted:
        out["promotional_credit"] = {"amount": money(granted), "currency": "USD"}
    return out


class SetPasswordBody(BaseModel):
    password: str = Field(min_length=8, max_length=200)


@router.post("/auth/set-password", tags=["auth"])
def set_password(body: SetPasswordBody, auth: AuthContext = Depends(get_auth),
                 db: Session = Depends(get_db)):
    """Set or change the account password. Requires a dashboard session (the
    emailed code proves control of the inbox); API keys cannot set passwords.
    Forgotten password: sign in with an emailed code and set a new one."""
    if auth.session is None:
        raise err("forbidden", "Setting a password requires an email-verified dashboard session.")
    user = db.get(User, auth.session.user_id)
    user.password_hash = hash_password(body.password)
    db.commit()
    return {"password_set": True}


class ProfileBody(BaseModel):
    role: str = Field(max_length=40)
    team_size: str = Field(max_length=40)
    use_case: str | list[str]
    heard_from: str = Field(max_length=40)
    company_website: str | None = Field(default=None, max_length=300)


@router.post("/auth/profile", tags=["auth"], include_in_schema=False)
def set_profile(body: ProfileBody, auth: AuthContext = Depends(get_auth),
                db: Session = Depends(get_db)):
    """Onboarding answers (app/onboarding.py): from the dashboard welcome screen, or from the
    onboarding of RouterGrowth's own app for the person signed in to it."""
    user_id = session_or_own_app_user(auth, "Saving onboarding answers")
    given = body.model_dump()
    answers = {field: onboarding.answer(field, given[field]) for field in onboarding.QUESTIONS}
    unknown = [field for field, value in answers.items() if value is None]
    if unknown:
        raise err("invalid_request", f"Unknown answer for {', '.join(unknown)}.")
    user = db.get(User, user_id)
    website = (body.company_website or "").strip()
    if website and onboarding.asks_company_website(user):
        _, domain = leadfinder.normalize_site(website)
        if domain in abuse.FREE_MAIL:
            raise err("invalid_request", "Enter your company's website, for example acme.com.")
        user.company_website = domain
    for field in onboarding.QUESTIONS:
        setattr(user, field, answers[field])
    user.profile_answered_at = datetime.now(timezone.utc)
    db.commit()
    return {"profile": onboarding.profile(user)}


class PasswordSignInBody(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=200)


_dummy_password_hash: str | None = None


def _dummy_hash() -> str:
    global _dummy_password_hash
    if _dummy_password_hash is None:
        _dummy_password_hash = hash_password("not-a-real-password-" + _secrets.token_hex(8))
    return _dummy_password_hash


@router.post("/auth/sign-in", tags=["auth"])
def password_sign_in(body: PasswordSignInBody, db: Session = Depends(get_db)):
    """Password sign-in for accounts that set one. Returns a dashboard
    session, same shape as verify-code. scrypt verification is deliberately
    slow; the response never says which of email/password was wrong."""
    email = body.email.lower()
    user = db.query(User).filter_by(email=email).first()
    stored = user.password_hash if (user is not None and user.password_hash) else _dummy_hash()
    ok = verify_password(body.password, stored)
    if user is None or not user.password_hash or not ok:
        raise err("invalid_credentials",
                  "Email or password is incorrect. Use Forgot password to reset it.")
    membership = team.landing(db, user)
    if membership is None:
        raise err("invalid_credentials", "This account has no workspace yet. Use Forgot password to finish setting it up.")
    org = db.get(Organization, membership.organization_id)
    token = generate_session_token()
    db.add(DashboardSession(user_id=user.id, organization_id=org.id,
                            token_hash=hash_api_key(token),
                            expires_at=datetime.now(timezone.utc) + timedelta(days=30)))
    db.commit()
    return {"session_token": token,
            "organization": {"id": org.id, "name": org.name},
            "created": False,
            "note": "Dashboard session, valid 30 days."}


@router.get("/first-job/open", include_in_schema=False)
def open_first_job(app: str = "claude", use_case: str = "", site: str = ""):
    """A short link for emails: opens a new Claude, ChatGPT or RouterGrowth Chat
    conversation with the first job filled in (app/first_run.py). site is a company domain; anything
    else is dropped, so the link cannot carry arbitrary text into the prompt."""
    if app not in first_run.OPEN_URLS:
        raise err("invalid_request", f"app is one of {', '.join(first_run.OPEN_URLS)}.")
    domain = site.lower().strip() if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", site.lower().strip()) else ""
    job = first_run.job(use_case or None, f"owner@{domain}" if domain else None)
    return RedirectResponse(job["open"][app], status_code=302)


@router.get("/pay/{token}", include_in_schema=False)
def open_pay_link(token: str, db: Session = Depends(get_db)):
    """A pay link from an insufficient_balance refusal (app/pay_links.py): a Stripe Checkout
    for that workspace, no sign-in. A plan link starts a plan only where none is billed;
    anything else (expired, forged, a plan already running, Stripe off) lands on the wallet."""
    wallet_page = f"{get_settings().public_web_url}/dashboard#/billing"
    link = pay_links.read(token)
    org = db.get(Organization, link["organization_id"]) if link else None
    if org is None or not stripe_gateway.is_configured():
        return RedirectResponse(wallet_page, status_code=303)
    try:
        if link["kind"] == "topup":
            amount = int(link["value"])
            if amount not in pay_links.PACKS:
                return RedirectResponse(wallet_page, status_code=303)
            session = stripe_gateway.create_topup_checkout_session(
                db, org, amount * 1_000_000, attribution={"source": "agent_pay_link"})
            return RedirectResponse(session["url"], status_code=303)
        plan = plans.PLANS.get(link["value"])
        if plan is None or pay_links.suggested_plan(db, org) is None:
            return RedirectResponse(wallet_page, status_code=303)
        return RedirectResponse(plans.choose(db, org, plan, {"source": "agent_pay_link"})["checkout_url"], status_code=303)
    except Exception:
        logging.getLogger(__name__).exception("pay link checkout failed for %s", org.id)
        return RedirectResponse(wallet_page, status_code=303)


@router.get("/auth/whoami", tags=["auth"])
def whoami(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    kind = "api_key" if auth.api_key else ("oauth" if auth.oauth_token else "session")
    out = {"organization": {"id": auth.organization.id, "name": auth.organization.name},
           "auth_kind": kind, "role": team.caller_role(db, auth)}
    if auth.api_key:
        out["api_key"] = {"id": auth.api_key.id, "name": auth.api_key.name,
                          "environment": auth.environment,
                          "display": f"{auth.api_key.key_prefix}...{auth.api_key.display_suffix}"}
    elif auth.oauth_token:
        if auth.oauth_token.scope in ("goss", "goss_social", "chorus"):
            out["user"] = {"id": auth.oauth_token.user_id}
        if auth.oauth_token.client_id in first_party_clients():
            user = db.get(User, auth.oauth_token.user_id)
            out["user"] = {"id": auth.oauth_token.user_id,
                           "email_verified": bool(user and user.email_unverified_at is None)}
            out["locked"] = verification.locked(db, auth.organization.id)
        out["oauth"] = {"environment": auth.environment,
                        "client_id": auth.oauth_token.client_id,
                        "scope": auth.oauth_token.scope,
                        "expires_at": auth.oauth_token.expires_at.isoformat()}
    else:
        user = db.get(User, auth.session.user_id)
        out["user"] = {"id": auth.session.user_id}
        out["session"] = {"environment": auth.environment,
                          "expires_at": auth.session.expires_at.isoformat(),
                          "password_set": bool(user and user.password_hash),
                          "email_verified": bool(user and user.email_unverified_at is None),
                          "profile": onboarding.profile(user),
                          "asks_company_website": onboarding.asks_company_website(user),
                          "app_onboarding": onboarding.in_app(user)}
        from .. import x_conversions
        x_hash = x_conversions.user_hashed_email(user)
        if x_hash:
            out["session"]["x_email_sha256"] = x_hash
        out["locked"] = verification.locked(db, auth.organization.id)
        out["chat_url"] = get_settings().chat_url.rstrip("/")
        out["first_job"] = first_run.job(user.use_case if user else None, user.email if user else None)
    return out



@router.get("/connected-apps", tags=["auth"])
def list_connected_apps(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Apps connected to this workspace over OAuth (claude.ai connectors and
    the like). One entry per live authorization, newest first."""
    rows = (db.query(OAuthToken)
            .filter(OAuthToken.organization_id == auth.organization.id,
                    OAuthToken.revoked_at.is_(None))
            .order_by(OAuthToken.created_at.desc()).all())
    client_ids = {t.client_id for t in rows}
    names = ({c.client_id: c.client_name for c in
              db.query(OAuthClient).filter(OAuthClient.client_id.in_(client_ids)).all()}
             if client_ids else {})
    return {"items": [{
        "id": t.id,
        "client_id": t.client_id,
        "name": names.get(t.client_id) or "Connected app",
        "scope": t.scope,
        "expires_at": t.expires_at.isoformat(),
        "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
        "created_at": t.created_at.isoformat(),
        **({"current": True} if auth.oauth_token is not None and auth.oauth_token.id == t.id else {}),
    } for t in rows]}


@router.delete("/connected-apps/{token_id}", tags=["auth"])
def revoke_connected_app(token_id: str, auth: AuthContext = Depends(get_auth),
                         db: Session = Depends(get_db)):
    """Disconnect an app: its access and refresh tokens stop working at once."""
    row = db.get(OAuthToken, token_id)
    if row is None or row.organization_id != auth.organization.id:
        raise err("invalid_request", f"Connected app '{token_id}' was not found for this organization.")
    if row.user_id != team.caller_user_id(auth):
        team.require_admin(db, auth, "Disconnecting a teammate's app")
    row.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"id": row.id, "revoked": True}


@router.delete("/auth/session", tags=["auth"])
def sign_out(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Revoke the calling dashboard session. No-op for API-key callers."""
    if auth.session is not None:
        auth.session.revoked_at = datetime.now(timezone.utc)
        db.commit()
    return {"signed_out": auth.session is not None}



@router.get("/catalog/capabilities", tags=["catalog"])
def list_capabilities(db: Session = Depends(get_db)):
    return {"items": [capability_payload(slug, db=db) for slug in listed_capabilities()]}


@router.get("/catalog/capabilities/{capability}", tags=["catalog"])
def get_capability_route(capability: str, db: Session = Depends(get_db)):
    if capability not in CAPABILITIES:
        raise err("capability_not_found", f"Unknown capability '{capability}'.")
    return capability_payload(capability, db=db)


def provider_payload(slug: str, db: Session | None = None, counts: dict[str, int] | None = None) -> dict:
    p = PROVIDERS[slug]
    wired = wired_capabilities(slug)
    raw = endpoints_mod.raw_status(slug)
    n = (counts or {}).get(slug) if counts is not None else (endpoints_mod.endpoint_count(db, slug) if db is not None else 0)
    return {"provider": slug, **p, "status": provider_status(slug),
            "live_capabilities": sorted(wired),
            "coverage": {c: wired_platforms(slug, c) for c in sorted(wired)},
            "endpoints": {"count": n or 0, "status": raw,
                          "reason": endpoints_mod.RAW_EXCLUDED.get(slug) if raw == "excluded" else None,
                          "list": f"/v1/catalog/providers/{slug}/endpoints"}}


@router.get("/catalog/providers", tags=["catalog"])
def list_providers(db: Session = Depends(get_db)):
    counts = endpoints_mod.counts_by_provider(db)
    return {"items": [provider_payload(slug, counts=counts) for slug in PROVIDERS]}


@router.get("/catalog/providers/{provider}", tags=["catalog"])
def get_provider_route(provider: str, db: Session = Depends(get_db)):
    if provider not in PROVIDERS:
        raise err("provider_not_available", f"Unknown provider '{provider}'.")
    return provider_payload(provider, db=db)


@router.get("/catalog/providers/{provider}/endpoints", tags=["catalog"])
def list_provider_endpoints(provider: str, q: str = "", limit: int = 50, offset: int = 0,
                            db: Session = Depends(get_db)):
    """Raw endpoints one provider serves. Free. Substring filter with ?q=;
    plain-language search is /v1/discover with \"provider\"."""
    if provider not in PROVIDERS:
        raise err("provider_not_available", f"Unknown provider '{provider}'.")
    rows = endpoints_mod.list_endpoints(db, provider, q=q, limit=limit, offset=offset)
    return {"provider": provider, "status": endpoints_mod.raw_status(provider),
            "total": endpoints_mod.endpoint_count(db, provider),
            "items": [endpoints_mod.endpoint_payload(db, r) for r in rows],
            "next_offset": offset + len(rows) if len(rows) == min(limit, 200) else None}


@router.get("/catalog/search", tags=["catalog"])
def catalog_search(q: str = "", db: Session = Depends(get_db)):
    return discover_mod.search(db, q, 20)


class DiscoverRequest(BaseModel):
    query: str
    limit: int = Field(default=10, ge=1, le=50)
    kind: str | None = Field(default=None, description="capability | endpoint; both when omitted")
    provider: str | None = Field(default=None, description="restrict to one provider's capabilities and endpoints")


@router.post("/discover", tags=["catalog"])
def discover(body: DiscoverRequest, db: Session = Depends(get_db)):
    """Ranked search over capabilities and raw provider endpoints, with
    relevance scores and next-step hints. Never executes a paid call."""
    if body.kind not in (None, "capability", "endpoint"):
        raise err("invalid_request", "kind must be 'capability' or 'endpoint'.")
    if body.provider and body.provider not in PROVIDERS:
        raise err("provider_not_available", f"Unknown provider '{body.provider}'.")
    return discover_mod.search(db, body.query, body.limit,
                               kinds={body.kind} if body.kind else None, provider=body.provider)


class InspectRequest(BaseModel):
    capability: str | None = None
    provider: str | None = None
    endpoint: str | None = None


@router.post("/inspect", tags=["catalog"])
def inspect(body: InspectRequest, auth: AuthContext = Depends(get_auth),
            db: Session = Depends(get_db)):
    if body.endpoint:
        if not body.provider:
            raise err("invalid_request", "Pass the provider with the endpoint.")
        if body.provider not in PROVIDERS:
            raise err("provider_not_available", f"Unknown provider '{body.provider}'.")
        row = endpoints_mod.get_endpoint(db, body.provider, body.endpoint)
        if row is None:
            raise err("endpoint_not_found", f"Unknown endpoint '{body.endpoint}' for {body.provider}. "
                                            f"List them at /v1/catalog/providers/{body.provider}/endpoints.")
        return endpoints_mod.endpoint_payload(db, row, full=True,
                                              markup_bps=pricing.workspace_markup_bps(db, auth.organization.id))
    if not body.capability:
        raise err("invalid_request", "Pass a capability, or a provider and an endpoint.")
    if body.capability not in CAPABILITIES:
        raise err("capability_not_found", f"Unknown capability '{body.capability}'.")
    return capability_payload(body.capability, db=db, markup_bps=pricing.workspace_markup_bps(db, auth.organization.id))



class RoutingOptions(BaseModel):
    provider: str = "auto"
    strategy: str = "best_value"
    max_cost: str | None = None
    allow_fallback: bool = True
    prefer: str | None = None
    fresh: bool = False
    allow_repeat: bool = False
    client: str | None = None


class ResponseOptions(BaseModel):
    include_raw: bool = False


class RunRequest(BaseModel):
    model_config = {"populate_by_name": True}
    capability: str | None = None
    provider: str | None = None
    endpoint: str | None = None
    path: dict | None = None
    query: dict | None = None
    input: dict | list = Field(default_factory=dict,
                               description="The capability's input, matching input_schema from /v1/inspect; for a raw "
                                           "endpoint, the provider's own request body. email.send takes `attachments`: "
                                           "[{filename, content_type, url | data_base64}], 10 files and 10 MB per message, "
                                           "inline data_base64 up to 4 MB in total, larger files by public https url.")
    routing: RoutingOptions = RoutingOptions()
    response: ResponseOptions = ResponseOptions()
    wait_seconds: int = Field(default=30, ge=0, le=120)
    async_mode: bool = Field(default=False, alias="async")
    record: dict | None = None
    into: dict | None = None


def routing_opts_of(body: RunRequest) -> dict:
    """The routing options a run is stored with, table links included."""
    opts = body.routing.model_dump()
    if not opts.get("client"):
        opts.pop("client", None)
    if body.response.include_raw and not body.endpoint:
        opts["include_raw"] = True
    if body.record is not None or body.into is not None:
        if body.endpoint:
            raise err("invalid_request", "A raw endpoint cannot save to a table: record and into work with "
                      "capabilities only. Run the endpoint without them, then write the rows with table_write.")
        if body.record is not None:
            opts["record"] = body.record
        if body.into is not None:
            opts["into"] = body.into
    return opts


@router.post("/run", tags=["runs"])
def run_capability(body: RunRequest, response: Response,
                   auth: AuthContext = Depends(get_auth),
                   idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
                   db: Session = Depends(get_db)):
    if auth.oauth_token and auth.oauth_token.scope in ("goss", "goss_social", "chorus") and (
            body.record is not None or body.into is not None):
        raise err("forbidden", "This grant runs calls only; it cannot write the workspace's tables.")
    if auth.oauth_token and auth.oauth_token.scope in ("goss", "goss_social"):
        from decimal import Decimal, InvalidOperation
        try:
            multi_source = auth.oauth_token.scope == "goss_social"
            ceiling = Decimal("0.08" if multi_source else "0.025")
            platforms = {"x", "reddit", "facebook", "hackernews"} if multi_source else {"x"}
            cap = Decimal(body.routing.max_cost or "NaN")
            valid_cap = cap.is_finite() and 0 < cap <= ceiling
        except InvalidOperation:
            valid_cap = False
        if (body.endpoint or body.capability not in ("web.scrape", "social.search") or
                not isinstance(body.input, dict) or not valid_cap or
                (body.capability == "social.search" and body.input.get("platform") not in platforms)):
            raise err("forbidden", "This Goss grant permits only its approved social sources and capped website requests.")
    if auth.oauth_token and auth.oauth_token.scope == "chorus":
        from ..chorus_policy import validate_chorus_run
        if not validate_chorus_run(body):
            raise err("forbidden", "FindUGC's grant permits capped public-social requests only.")
    if body.capability in whitelabel.CONNECT_CAPABILITIES and whitelabel.applies(auth) \
            and isinstance(body.input, dict) and body.input.get("return_url"):
        whitelabel.check_return_url(str(body.input["return_url"]))
    org_id = auth.organization.id
    wait_s = 0 if body.async_mode else body.wait_seconds
    if idempotency_key:
        existing = db.query(IdempotencyRecord).filter_by(
            organization_id=org_id, endpoint="/v1/run", idempotency_key=idempotency_key).first()
        if existing and _refused_before_any_provider(db, existing.run_id):
            db.query(IdempotencyRecord).filter_by(id=existing.id).delete(synchronize_session=False)
            db.commit()
            existing = None
        if existing:
            response.headers["Idempotent-Replay"] = "true"
            return _answer_run(db, response, existing.run_id, wait_s)

    if body.endpoint:
        payload = {"body": body.input, "query": body.query or {}, "path": body.path or {}}
        provider = body.provider or (body.routing.provider if body.routing.provider != "auto" else None)
    else:
        if not isinstance(body.input, dict):
            raise err("invalid_request", "input must be an object for a capability run.")
        payload, provider = body.input, None
    run = create_run(db, organization_id=org_id,
                     api_key_id=auth.api_key.id if auth.api_key else None,
                     credential=auth.credential, surface=auth.surface,
                     environment=auth.environment, capability=body.capability,
                     payload=payload, routing_opts=routing_opts_of(body), status="queued",
                     provider=provider, endpoint=body.endpoint)
    if idempotency_key:
        db.add(IdempotencyRecord(organization_id=org_id, endpoint="/v1/run",
                                 idempotency_key=idempotency_key, run_id=run.id))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            db.query(ApiRun).filter(ApiRun.id == run.id, ApiRun.status == "queued").update(
                {"status": "cancelled", "error_code": "duplicate_request",
                 "error_message": "Superseded by a concurrent request with the same Idempotency-Key.",
                 "finished_at": datetime.now(timezone.utc)}, synchronize_session=False)
            db.commit()
            winner = db.query(IdempotencyRecord).filter_by(
                organization_id=org_id, endpoint="/v1/run", idempotency_key=idempotency_key).one()
            response.headers["Idempotent-Replay"] = "true"
            return _answer_run(db, response, winner.run_id, wait_s)
    worker.submit(run.id)
    return _answer_run(db, response, run.id, wait_s)


def _refused_before_any_provider(db: Session, run_id: str) -> bool:
    """A run that failed before any provider was called: refused on max_cost,
    the balance or the input, with nothing charged. An interrupted run has no
    attempt either, but its provider call may have gone out (a send): it keeps
    its key."""
    run = db.get(ApiRun, run_id)
    return (run is not None and run.status == "failed" and run.error_code != "interrupted"
            and not run.attempts and not run.charged_micro)


def _answer_run(db: Session, response: Response, run_id: str, wait_s: float):
    """Wait up to wait_s for the run, then 200 with the finished run or 202 with
    the pending one. Pre-execution failures (routing, balance, validation, the
    spend guard) are raised as the errors the synchronous API always returned."""
    def _done() -> bool:
        db.expire_all()
        r = db.get(ApiRun, run_id)
        return r is not None and r.status in TERMINAL
    if wait_s > 0:
        worker.wait(run_id, wait_s, _done)
    db.expire_all()
    run = db.get(ApiRun, run_id)
    if run.status in TERMINAL:
        pending = worker.take_error(run_id)
        worker.forget(run_id)
        if pending is not None:
            raise pending
        return run_payload(run)
    response.status_code = 202
    return run_payload(run)


@router.get("/runs/activity", tags=["runs"])
def runs_activity(days: int = 30, user_id: str | None = None, auth: AuthContext = Depends(get_auth),
                  db: Session = Depends(get_db)):
    """What the workspace ran per UTC day over the last `days` days (1 to 365,
    today included): runs, how many succeeded and what they were charged, by
    capability, or by provider for raw endpoint runs. One grouped query over
    the run log, so a year of activity is a few hundred rows, never the runs.

    `user_id` keeps one person's runs: the ones they made signed in, with a
    key they created or through a loop they set up. Admins ask for anyone on
    the team, a member for themself. The answer then says since when runs
    carry who made them (`person.since`): earlier days are unknown, not empty."""
    days = max(1, min(int(days), 365))
    today = datetime.now(timezone.utc).date()
    first = today - timedelta(days=days - 1)
    since = datetime(first.year, first.month, first.day, tzinfo=timezone.utc)
    day = func.date(ApiRun.created_at)
    raw_provider = case((ApiRun.capability.is_(None), ApiRun.provider), else_=None)
    q = db.query(day, ApiRun.capability, raw_provider, func.count(ApiRun.id),
                 func.sum(case((ApiRun.status == "succeeded", 1), else_=0)),
                 func.coalesce(func.sum(ApiRun.charged_micro), 0)).filter(
        ApiRun.organization_id == auth.organization.id, ApiRun.created_at >= since)
    mine = access.run_condition(db, auth.organization.id)
    if mine is not None:
        q = q.filter(mine)
    person = None
    if user_id:
        if user_id != team.caller_user_id(auth):
            team.require_admin(db, auth, "Reading a teammate's activity")
        if team.membership(db, auth.organization.id, user_id) is None:
            raise err("not_found", "That person is not in this workspace.")
        q = q.filter(ApiRun.acting_user_id == user_id)
        began = db.query(func.min(ApiRun.created_at)).filter(
            ApiRun.organization_id == auth.organization.id, ApiRun.acting_user_id.isnot(None)).scalar()
        person = {"user_id": user_id, "since": began.date().isoformat() if began else None}
    rows = q.group_by(day, ApiRun.capability, raw_provider).order_by(day).all()
    return {"days": days, "from": first.isoformat(), "to": today.isoformat(),
            **({"person": person} if person else {}),
            "items": [{"day": str(d)[:10], "capability": capability, "provider": provider, "runs": int(n),
                       "succeeded": int(ok or 0), "charged": billing.from_micro(int(charged))}
                      for d, capability, provider, n, ok, charged in rows]}


@router.get("/runs", tags=["runs"])
def list_runs(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db),
              status: str | None = None, capability: str | None = None,
              provider: str | None = None, endpoint: str | None = None,
              api_key_id: str | None = None, client: str | None = None, limit: int = 50,
              user_id: str | None = None):
    q = db.query(ApiRun).filter_by(organization_id=auth.organization.id)
    if user_id:
        if user_id != team.caller_user_id(auth):
            team.require_admin(db, auth, "Reading a teammate's runs")
        q = q.filter(ApiRun.acting_user_id == user_id)
    if client:
        from .. import clients as clients_mod
        q = q.filter(clients_mod.only(ApiRun.client, "" if client.strip().lower() == "none" else clients_mod.norm(client)))
    mine = access.run_condition(db, auth.organization.id)
    if mine is not None:
        q = q.filter(mine)
    if api_key_id:
        q = q.filter_by(api_key_id=api_key_id)
    if status:
        q = q.filter_by(status=status)
    if capability:
        q = q.filter_by(capability=capability)
    if provider:
        q = q.filter_by(provider=provider)
    if endpoint:
        q = q.filter_by(endpoint=endpoint)
    runs = q.order_by(ApiRun.created_at.desc()).limit(min(limit, 200)).all()
    return {"items": [run_payload(r, include_result=False) for r in runs]}


@router.get("/runs/{run_id}", tags=["runs"])
def get_run(run_id: str, response: Response, wait: int = 0,
            auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """One run. Pass ?wait=N (up to 120 seconds) to long-poll until it finishes."""
    run = db.get(ApiRun, run_id)
    if run is None or run.organization_id != auth.organization.id or not access.may_read_run(db, run):
        raise err("invalid_request", f"Run '{run_id}' was not found for this organization.")
    if run.status in TERMINAL:
        return run_payload(run)
    wait_s = max(0, min(int(wait or 0), 120))
    if wait_s:
        def _done() -> bool:
            db.expire_all()
            r = db.get(ApiRun, run_id)
            return r is not None and r.status in TERMINAL
        worker.wait(run_id, wait_s, _done)
        db.expire_all()
        run = db.get(ApiRun, run_id)
    if run.status not in TERMINAL:
        response.status_code = 202
    return run_payload(run)


@router.post("/runs/{run_id}/cancel", tags=["runs"])
def cancel_run(run_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    run = db.get(ApiRun, run_id)
    if run is None or run.organization_id != auth.organization.id or not access.may_read_run(db, run):
        raise err("invalid_request", f"Run '{run_id}' was not found for this organization.")
    if run.status == "queued":
        flipped = db.query(ApiRun).filter(ApiRun.id == run.id, ApiRun.status == "queued").update(
            {"status": "cancelled", "error_code": "cancelled",
             "error_message": "Cancelled before execution; nothing was charged.",
             "finished_at": datetime.now(timezone.utc)}, synchronize_session=False)
        db.commit()
        db.refresh(run)
        if flipped == 1:
            worker.forget(run.id)
            return run_payload(run)
    if run.status in TERMINAL:
        raise err("invalid_request", f"Run is already {run.status}.")
    raise err("invalid_request", "Run is executing at the provider and cannot be stopped; "
                                 "it settles or releases on its own within the provider timeout.")



class HistoryRequest(BaseModel):
    subjects: list[str] = Field(min_length=1, max_length=history_mod.MAX_SUBJECTS)
    kind: str | None = None


@router.get("/history", tags=["runs"])
def get_history(q: str, kind: str | None = None, limit: int = 50,
                auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Every run on record that mentions one subject (an email, domain, LinkedIn URL,
    URL, handle, phone or name), in its input or its result. Newest first, with the
    outbound touches, the paid results worth reusing, and hints. Free."""
    out = history_mod.lookup(db, auth.organization.id, q, kind, limit)
    if not features.enabled(db, auth.organization.id, "tables"):
        return out
    state = tables_mod.subject_state(db, auth.organization.id, out["subject"]["kind"], out["subject"]["normalized"])
    out.update(state)
    if state["suppressed"]:
        out["hints"].insert(0, f"Suppressed ({state['suppressed']['reason']}): never contact this subject.")
    if state["rows"]:
        out["hints"].append("In tables: " + ", ".join(f"{r['table']} ({r['status']})" for r in state["rows"][:5]) + ".")
    return out


@router.post("/history", tags=["runs"])
def batch_history(body: HistoryRequest, auth: AuthContext = Depends(get_auth),
                  db: Session = Depends(get_db)):
    """Compact history for up to 200 subjects at once: seen or not, contacted or not,
    the reusable result if any. The dedupe pass before a batch run. Free."""
    out = history_mod.lookup_many(db, auth.organization.id, body.subjects, body.kind)
    if not features.enabled(db, auth.organization.id, "tables"):
        return out
    for item in out["items"]:
        subject = item["subject"]
        if subject.get("normalized") is None:
            continue
        state = tables_mod.subject_state(db, auth.organization.id, subject["kind"], subject["normalized"])
        item["in_tables"] = [f"{r['table']} ({r['status']})" for r in state["rows"]]
        item["suppressed"] = bool(state["suppressed"])
    return out



class WatchRequest(RunRequest):
    """A run to keep: same body as /v1/run plus a name. The first run keys
    every record; refreshes answer with what changed."""
    name: str | None = None


def _watch_or_404(db: Session, org_id: str, watch_id: str) -> Watch:
    w = db.get(Watch, watch_id)
    if w is None or w.organization_id != org_id or not access.may_read_watch(db, w):
        raise err("not_found", f"No watch {watch_id} in this organization.")
    return w


def _start_watch_run(db: Session, auth: AuthContext, w: Watch, wait_s: float, response: Response) -> dict:
    """Queue the watch's query as a run, wait like /v1/run, fold the result in
    when it finishes, and answer with the watch, the run receipt and the changes."""
    if w.pending_run_id:
        pending = db.get(ApiRun, w.pending_run_id)
        if pending is not None and pending.status not in TERMINAL:
            raise err("conflict", f"Watch {w.id} is already refreshing (run {pending.id}); wait for it with GET /v1/watch/{w.id}?wait=60.")
    if w.endpoint:
        payload = {"body": w.input.get("body", w.input), "query": w.input.get("query") or {}, "path": w.input.get("path") or {}}
    else:
        payload = w.input
    run = create_run(db, organization_id=w.organization_id,
                     api_key_id=auth.api_key.id if auth.api_key else None,
                     credential=auth.credential, surface=auth.surface,
                     environment=auth.environment, capability=w.capability,
                     payload=payload, routing_opts={**(w.routing_opts or {}), "fresh": True}, status="queued",
                     provider=w.provider if w.endpoint else None, endpoint=w.endpoint)
    w.pending_run_id = run.id
    db.commit()
    worker.submit(run.id)
    return _answer_watch(db, response, w, wait_s)


def _answer_watch(db: Session, response: Response, w: Watch, wait_s: float) -> dict:
    run_id = w.pending_run_id
    if run_id and wait_s > 0:
        def _done() -> bool:
            db.expire_all()
            r = db.get(ApiRun, run_id)
            return r is not None and r.status in TERMINAL
        worker.wait(run_id, wait_s, _done)
    db.expire_all()
    w = db.get(Watch, w.id)
    if run_id:
        run = db.get(ApiRun, run_id)
        if run is not None and run.status in TERMINAL:
            pending_error = worker.take_error(run_id)
            worker.forget(run_id)
            watch_mod.reconcile(db, w)
            if pending_error is not None:
                raise pending_error
        else:
            response.status_code = 202
            return {"watch": watch_mod.summary(w), "run": run_payload(run, include_result=False) if run else None,
                    "changes": None}
    last = db.get(ApiRun, w.last_run_id) if w.last_run_id else None
    return {"watch": watch_mod.summary(w),
            "run": run_payload(last, include_result=False) if last else None,
            "changes": watch_mod.changes(db, w)}


@router.post("/watch", tags=["watches"])
def create_watch(body: WatchRequest, response: Response, auth: AuthContext = Depends(get_auth),
                 db: Session = Depends(get_db)):
    """Save a query and run it once. Every record of the result is keyed and
    fingerprinted; POST /v1/watch/{id}/refresh reruns it and returns only what changed."""
    if body.endpoint:
        if not body.provider or body.provider == "auto":
            raise err("invalid_request", "A raw endpoint watch needs `provider` next to `endpoint`.")
        stored_input = {"body": body.input, "query": body.query or {}, "path": body.path or {}}
        capability = None
    else:
        if not body.capability:
            raise err("invalid_request", "Pass a capability, or provider + endpoint for a raw endpoint.")
        if not isinstance(body.input, dict):
            raise err("invalid_request", "input must be an object for a capability watch.")
        stored_input, capability = body.input, body.capability
    if body.record is not None:
        raise err("invalid_request", "A watch reruns a query; link rows with into (each refresh lands its records "
                                     "as rows), not record.")
    if body.into is not None:
        features.require(db, auth.organization.id, "tables")
        tables_mod.validate_links(db, auth.organization.id, capability, {"into": body.into})
    w = Watch(organization_id=auth.organization.id, created_by_user_id=access.actor(db),
              name=(body.name or "").strip() or None,
              capability=capability, provider=body.provider if body.endpoint else None, endpoint=body.endpoint,
              input=stored_input, routing_opts=routing_opts_of(body), fingerprints={})
    db.add(w)
    db.commit()
    response.status_code = 201
    return _start_watch_run(db, auth, w, 0 if body.async_mode else body.wait_seconds, response)


@router.post("/watch/{watch_id}/refresh", tags=["watches"])
def refresh_watch(watch_id: str, response: Response, wait: int = 30, auth: AuthContext = Depends(get_auth),
                  db: Session = Depends(get_db)):
    """Rerun the watch's query (billed like any run) and answer with the new and
    changed records only, plus the keys that disappeared."""
    w = _watch_or_404(db, auth.organization.id, watch_id)
    return _start_watch_run(db, auth, w, max(0, min(int(wait), 120)), response)


@router.get("/watch", tags=["watches"])
def list_watches(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db), limit: int = 50):
    q = (db.query(Watch).filter_by(organization_id=auth.organization.id)
         .order_by(Watch.created_at.desc()).limit(max(1, min(int(limit), 200))))
    return {"items": [watch_mod.summary(w) for w in q.all() if access.may_read_watch(db, w)]}


@router.get("/watch/{watch_id}", tags=["watches"])
def get_watch(watch_id: str, response: Response, wait: int = 0, auth: AuthContext = Depends(get_auth),
              db: Session = Depends(get_db)):
    """The watch, its last run receipt and the last changes with records. `wait`
    holds the request while a refresh is still executing."""
    w = _watch_or_404(db, auth.organization.id, watch_id)
    return _answer_watch(db, response, w, max(0, min(int(wait), 120)))


@router.delete("/watch/{watch_id}", tags=["watches"])
def delete_watch(watch_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    w = _watch_or_404(db, auth.organization.id, watch_id)
    db.delete(w)
    db.commit()
    return {"deleted": watch_id}



@router.get("/events", tags=["events"])
def list_events(after: str | None = None, since: str | None = None, types: str | None = None, limit: int = 50,
                auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """What happened on the workspace's inboxes and connected accounts, oldest
    first: replies, bounces, LinkedIn messages, dropped sessions. Pass the
    previous page's `next_after` as `after` to read only what is new. Free."""
    return events_mod.listing(db, auth.organization.id, after=after, since=since, types=types, limit=limit)


class WebhookRequest(BaseModel):
    url: str
    events: list[str] = Field(default_factory=list)
    description: str | None = None


class WebhookUpdate(BaseModel):
    url: str | None = None
    events: list[str] | None = None
    description: str | None = None
    enabled: bool | None = None


def _webhook_or_404(db: Session, org_id: str, webhook_id: str) -> WebhookEndpoint:
    e = db.get(WebhookEndpoint, webhook_id)
    if e is None or e.organization_id != org_id:
        raise err("not_found", f"No webhook {webhook_id} in this organization.")
    return e


@router.post("/webhooks", tags=["events"], status_code=201)
def create_webhook(body: WebhookRequest, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Register a URL to receive the workspace's events. The signing secret
    is in this response only. In a team, admins only: a webhook receives every
    mailbox's and account's events."""
    team.require_admin(db, auth, "Adding a webhook")
    e = webhooks_mod.create(db, auth.organization.id, body.url, body.events, body.description)
    return {"webhook": webhooks_mod.endpoint_payload(e, secret=True),
            "note": "Store the secret now: it signs every delivery and is not shown again."}


@router.get("/webhooks", tags=["events"])
def list_webhooks(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    rows = (db.query(WebhookEndpoint).filter_by(organization_id=auth.organization.id)
            .order_by(WebhookEndpoint.created_at).all())
    return {"items": [webhooks_mod.endpoint_payload(e) for e in rows],
            "event_types": [{"type": k, "description": v} for k, v in events_mod.EVENT_TYPES.items()]}


@router.get("/webhooks/{webhook_id}", tags=["events"])
def get_webhook(webhook_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The endpoint and its last 20 deliveries."""
    team.require_admin(db, auth, "Reading a webhook's deliveries")
    e = _webhook_or_404(db, auth.organization.id, webhook_id)
    recent = (db.query(WebhookDelivery).filter_by(endpoint_id=e.id)
              .order_by(WebhookDelivery.created_at.desc()).limit(20).all())
    return {"webhook": webhooks_mod.endpoint_payload(e),
            "deliveries": [webhooks_mod.delivery_payload(d) for d in recent]}


@router.patch("/webhooks/{webhook_id}", tags=["events"])
def update_webhook(webhook_id: str, body: WebhookUpdate, auth: AuthContext = Depends(get_auth),
                   db: Session = Depends(get_db)):
    team.require_admin(db, auth, "Changing a webhook")
    e = _webhook_or_404(db, auth.organization.id, webhook_id)
    e = webhooks_mod.update(db, e, url=body.url, events=body.events, description=body.description, enabled=body.enabled)
    return {"webhook": webhooks_mod.endpoint_payload(e)}


@router.delete("/webhooks/{webhook_id}", tags=["events"])
def delete_webhook(webhook_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    team.require_admin(db, auth, "Deleting a webhook")
    e = _webhook_or_404(db, auth.organization.id, webhook_id)
    db.query(WebhookDelivery).filter_by(endpoint_id=e.id).delete(synchronize_session=False)
    db.delete(e)
    db.commit()
    return {"deleted": webhook_id}


@router.post("/webhooks/{webhook_id}/test", tags=["events"])
def test_webhook(webhook_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Send one signed `webhook.test` event to the endpoint now and report how it answered."""
    team.require_admin(db, auth, "Testing a webhook")
    return webhooks_mod.test(_webhook_or_404(db, auth.organization.id, webhook_id))


async def _raw_body(request: Request) -> bytes:
    return await request.body()


@router.post("/inbound/agentmail", include_in_schema=False)
def agentmail_inbound(request: Request, raw: bytes = Depends(_raw_body), db: Session = Depends(get_db)):
    """AgentMail's events for every inbox. No bearer auth: authenticity comes
    from the Svix signature. Answers 200 for anything authentic, used or not,
    so the provider does not retry what we chose to drop."""
    import json as _json

    if not events_mod.verify_svix(events_mod.agentmail_secret(db), request.headers, raw):
        raise err("invalid_request", "Unrecognized signature.")
    try:
        body = _json.loads(raw)
    except ValueError:
        raise err("invalid_request", "Body is not JSON.")
    event = events_mod.ingest_agentmail(db, body) if isinstance(body, dict) else None
    return {"received": True, "recorded": event is not None}


@router.post("/inbound/resend", include_in_schema=False)
def resend_inbound(request: Request, raw: bytes = Depends(_raw_body), db: Session = Depends(get_db)):
    """Resend's email.received events, for DMARC aggregate reports mailed to a
    report address (app/dmarc.py). Svix-signed like AgentMail. Mail to any
    other address is dropped unread. Answers 503 when Resend cannot hand over
    the attachments yet, so it retries; a retried report is deduplicated."""
    import json as _json

    from .. import dmarc

    if not events_mod.verify_svix(events_mod.resend_secret(db), request.headers, raw):
        raise err("invalid_request", "Unrecognized signature.")
    try:
        body = _json.loads(raw)
    except ValueError:
        raise err("invalid_request", "Body is not JSON.")
    if not isinstance(body, dict) or body.get("type") != "email.received" or not isinstance(body.get("data"), dict):
        return {"received": True, "recorded": False}
    try:
        out = dmarc.ingest_resend(db, body["data"])
    except dmarc.FetchError:
        return JSONResponse(status_code=503, content={"received": False, "retry": True})
    return {"received": True, "recorded": out["stored"] > 0}


@router.post("/inbound/unipile", include_in_schema=False)
def unipile_inbound(body: dict, db: Session = Depends(get_db),
                    unipile_auth: str | None = Header(default=None, alias="Unipile-Auth")):
    """Unipile's events for every connected account, authenticated by the
    header value our webhooks were registered with."""
    import hmac as _hmac

    if not unipile_auth or not _hmac.compare_digest(unipile_auth, events_mod.unipile_auth()):
        raise err("invalid_request", "Unrecognized callback.")
    return {"received": True, "recorded": events_mod.ingest_unipile(db, body) is not None}



@router.get("/wallet", tags=["wallet"])
def get_wallet(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    wallet = billing.get_or_create_wallet(db, auth.organization.id)
    return {
        "currency": wallet.currency,
        "balance": money(wallet.balance_micro),
        "reserved": money(wallet.reserved_micro),
        "available": money(billing.available_micro(wallet)),
        **({"unlimited": True} if billing.unlimited(auth.organization.id) else {}),
        **({"signup_credit": {"left": money(left["amount_micro"]), "expires_at": left["expires_at"].isoformat()}}
           if (left := verification.signup_credit_left(db, wallet.id)) else {}),
        **({"trial_rate_until": until.isoformat()} if (until := pricing.trial_until(db, auth.organization)) else {}),
    }


@router.get("/wallet/transactions", tags=["wallet"])
def wallet_transactions(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db),
                        limit: int = 50, client: str | None = None):
    """The ledger, newest first. An entry a run caused carries that run's client; `client` keeps one
    client's entries ("none": the entries of runs with no client)."""
    from .. import clients as clients_mod
    wallet = billing.get_or_create_wallet(db, auth.organization.id)
    q = db.query(WalletLedgerEntry, ApiRun.client).outerjoin(
        ApiRun, and_(ApiRun.id == WalletLedgerEntry.reference, ApiRun.organization_id == auth.organization.id))
    q = q.filter(WalletLedgerEntry.wallet_id == wallet.id)
    if client:
        q = q.filter(ApiRun.id.isnot(None),
                     clients_mod.only(ApiRun.client, "" if client == "none" else clients_mod.norm(client)))
    rows = q.order_by(WalletLedgerEntry.created_at.desc()).limit(max(1, min(limit, 200))).all()
    return {"items": [{
        "id": r.id, "type": r.type, "amount": money(r.amount_micro),
        "balance_after": money(r.balance_after_micro), "reference": r.reference,
        **({"client": c} if c else {}),
        "note": r.note, "created_at": r.created_at.isoformat(),
    } for r, c in rows]}


class TopupRequest(BaseModel):
    amount: str
    datafast_visitor_id: str | None = None
    datafast_session_id: str | None = None


@router.post("/wallet/topups/checkout", tags=["wallet"])
def create_topup(body: TopupRequest, request: Request, auth: AuthContext = Depends(get_auth),
                 db: Session = Depends(get_db)):
    """Start a card top-up on Stripe Checkout and return its URL. The wallet is
    credited by the verified Stripe webhook once the payment succeeds, never by
    this endpoint's response. In development (no Stripe configured), test keys
    receive a simulated credit, clearly labeled.
    """
    team.require_admin(db, auth, "Adding funds")
    settings = get_settings()
    amount_micro = billing.to_micro(body.amount)
    if amount_micro < 10_000_000:
        raise err("invalid_request", "Minimum self-service top-up is $10.00.")
    if settings.stripe_secret_key:
        back = return_base(auth) + "/billing" if own_app(auth) else None
        session = stripe_gateway.create_topup_checkout_session(
            db, auth.organization, amount_micro,
            success_url=back and back + "?topup=success",
            cancel_url=back and back + "?topup=cancelled",
            attribution=stripe_gateway.attribution_meta(body.model_dump(), request.cookies))
        return {"status": "checkout", "checkout_url": session["url"], "session_id": session["id"],
                "note": "The wallet is credited by the Stripe webhook once payment succeeds."}
    if auth.environment != "test":
        raise err("forbidden", "Live top-ups require Stripe, which is not enabled yet.")
    wallet = billing.get_or_create_wallet(db, auth.organization.id)
    entry = billing.credit(db, wallet.id, amount_micro, "topup",
                           note="simulated test-mode top-up (no payment collected)")
    referrals.maybe_grant_deposit_bonus(db, auth.organization.id, amount_micro, entry.id)
    return {"status": "credited", "mode": "test_simulation", "transaction_id": entry.id,
            "balance": money(entry.balance_after_micro)}


class X402TopupRequest(BaseModel):
    amount: str | int | float | None = None


@router.post("/wallet/topups/x402", tags=["wallet"])
def create_x402_topup(request: Request, body: X402TopupRequest | None = None, amount: str | None = None,
                      auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Add credit by paying USDC over x402, with no card and no checkout page.

    Send the amount in dollars, in the body or as ?amount=. Without a payment
    the answer is 402 with the terms in the PAYMENT-REQUIRED header (x402
    version 2, exact scheme, USDC). An x402 client signs them and repeats the
    request with PAYMENT-SIGNATURE; the answer is then 200 with the new
    balance and the transfer in PAYMENT-RESPONSE. The wallet is credited only
    once the transfer has settled on chain. Sending a settled payment again
    returns the same receipt and credits nothing more.
    """
    if not x402.is_configured():
        raise err("forbidden", "x402 top-ups are not enabled.")
    asked = amount if amount is not None else (body.amount if body is not None else None)
    amount_micro = x402.amount_micro_of(None if asked is None else str(asked))
    url = get_settings().public_api_url.rstrip("/") + request.url.path
    if request.url.query:
        url += f"?{request.url.query}"
    header = request.headers.get(x402.PAYMENT_SIGNATURE_HEADER)
    try:
        if not header:
            if request.headers.get("X-PAYMENT"):
                raise x402.Refused("invalid_x402_version",
                                   "X-PAYMENT is x402 version 1. This endpoint takes version 2: read the terms "
                                   f"from {x402.PAYMENT_REQUIRED_HEADER} and pay with {x402.PAYMENT_SIGNATURE_HEADER}.")
            headers, content = x402.payment_required(amount_micro, url)
            return JSONResponse(status_code=402, content=content, headers=headers)
        headers, content = x402.topup(db, auth.organization, auth.api_key.id if auth.api_key else None,
                                      amount_micro, header)
    except x402.Refused as refused:
        headers, content = x402.payment_required(amount_micro, url, error=refused.reason, message=refused.message)
        return JSONResponse(status_code=402, content=content, headers=headers)
    return JSONResponse(content=content, headers=headers)


class AutoTopupRequest(BaseModel):
    enabled: bool
    threshold: str = "10"
    amount: str = "20"


def _auto_topup_payload(setting) -> dict:
    return {
        "enabled": setting.enabled,
        "threshold": money(setting.threshold_micro),
        "amount": money(setting.amount_micro),
        "last_error": setting.last_error,
    }


@router.get("/wallet/auto-topup", tags=["wallet"])
def get_auto_topup(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return _auto_topup_payload(stripe_gateway.get_auto_topup(db, auth.organization.id))


@router.post("/wallet/auto-topup", tags=["wallet"])
def set_auto_topup(body: AutoTopupRequest, auth: AuthContext = Depends(get_auth),
                   db: Session = Depends(get_db)):
    session_or_own_app_user(auth, "Changing auto top-up")
    team.require_admin(db, auth, "Changing auto top-up")
    if body.enabled and not stripe_gateway.is_configured():
        raise err("forbidden", "Auto top-up requires Stripe, which is not configured.")
    setting = stripe_gateway.configure_auto_topup(
        db, auth.organization, body.enabled,
        billing.to_micro(body.threshold), billing.to_micro(body.amount))
    return _auto_topup_payload(setting)


@router.get("/wallet/invoices", tags=["wallet"])
def wallet_invoices(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The invoices for card top-ups, auto top-ups and plan payments, newest first."""
    session_or_own_app_user(auth, "Reading invoices")
    team.require_admin(db, auth, "Reading invoices")
    return stripe_gateway.list_invoices(db, auth.organization.id)


@router.get("/wallet/invoices/{invoice_id}", tags=["wallet"])
def wallet_invoice(invoice_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """One invoice in full: issuer, billing details, lines and totals. The
    dashboard draws the document from it."""
    session_or_own_app_user(auth, "Reading invoices")
    team.require_admin(db, auth, "Reading invoices")
    return stripe_gateway.get_invoice(db, auth.organization.id, invoice_id)



@router.get("/plan", tags=["wallet"])
def get_plan(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The monthly plan in effect (null: pay per call), the subscription
    behind it and the plans on offer. A plan takes a share off RouterGrowth's
    margin on every call; the provider's cost is never discounted."""
    return plans.overview(db, auth.organization)


class PlanRequest(BaseModel):
    plan: str
    datafast_visitor_id: str | None = None
    datafast_session_id: str | None = None


@router.post("/plan", tags=["wallet"])
def choose_plan(body: PlanRequest, request: Request, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Start a plan (Stripe Checkout), switch plans (an upgrade applies now and
    charges the prorated difference, a downgrade from the next renewal) or
    resume one set to cancel."""
    session_or_own_app_user(auth, "Changing the plan")
    team.require_admin(db, auth, "Changing the plan")
    plan = plans.PLANS.get(body.plan)
    if plan is None:
        raise err("invalid_request", f"Unknown plan {body.plan!r}; choose one of: {', '.join(plans.PLANS)}.")
    if stripe_gateway.is_configured():
        return plans.choose(db, auth.organization, plan,
                            stripe_gateway.attribution_meta(body.model_dump(), request.cookies),
                            back=return_base(auth) + "/billing" if own_app(auth) else None)
    if auth.environment != "test":
        raise err("forbidden", "Plans require Stripe, which is not enabled yet.")
    return plans.simulate(db, auth.organization, plan)


@router.post("/plan/cancel", tags=["wallet"])
def cancel_plan(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Stop renewing. The plan and its discount run to the end of the period already paid."""
    session_or_own_app_user(auth, "Cancelling the plan")
    team.require_admin(db, auth, "Cancelling the plan")
    if stripe_gateway.is_configured():
        return plans.cancel(db, auth.organization)
    if auth.environment != "test":
        raise err("forbidden", "Plans require Stripe, which is not enabled yet.")
    return plans.simulate(db, auth.organization, None)


@router.post("/plan/portal", tags=["wallet"])
def plan_portal(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """A Stripe billing page for the saved card, billing details and invoices."""
    session_or_own_app_user(auth, "Managing billing")
    team.require_admin(db, auth, "Managing billing")
    if not stripe_gateway.is_configured():
        raise err("forbidden", "Billing management requires Stripe, which is not configured.")
    return {"url": plans.portal_url(db, auth.organization,
                                    back=return_base(auth) + "/billing" if own_app(auth) else None)}



@router.get("/referrals", tags=["referrals"])
def get_referrals(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Your referral code and link, program terms, and what your referrals
    have earned you. The code is minted on first call."""
    return referrals.overview(db, auth.organization.id)


@router.get("/referrals/terms", tags=["referrals"])
def get_referral_terms(code: str = "", db: Session = Depends(get_db)):
    """What a referral link offers the person invited through it (public, for
    the dashboard's invite banner). An unknown code reads as the public
    program, so the answer never says whether a code exists."""
    return referrals.terms_for_code(db, code[:32])



class ReviewClaimRequest(BaseModel):
    review_url: str = Field(min_length=1, max_length=500)


@router.get("/rewards/reviews", include_in_schema=False)
def get_review_rewards(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The dashboard's Free credits page: the review platforms on offer, this
    workspace's claim on each and what it earned (app/review_rewards.py)."""
    return review_rewards.overview(db, auth.organization.id)


@router.post("/rewards/reviews/{platform}", include_in_schema=False)
def claim_review_reward(platform: str, body: ReviewClaimRequest, background: BackgroundTasks,
                        auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Hand in the link to a published review. An operator verifies it before
    the credit lands, so this is a person's action: a session, or our own app."""
    user_id = session_or_own_app_user(auth, "Claiming a review reward")
    notice = review_rewards.submit(db, auth.organization.id, user_id, platform, body.review_url)
    if notice:
        background.add_task(review_rewards.notify_operators, notice)
    return review_rewards.overview(db, auth.organization.id)


class AppRequest(BaseModel):
    app: str = Field(max_length=200)
    use: str | None = Field(default=None, max_length=4000)
    url: str | None = Field(default=None, max_length=1000)


@router.post("/apps/requests", include_in_schema=False)
def request_app(body: AppRequest, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The Apps page's "Request an app": name an app we do not connect yet
    and say what the agents would do with it. It is mailed to the team's
    inbox with the person as the reply-to (app/app_requests.py), so this is a
    person's action: a session, or our own app."""
    user = db.get(User, session_or_own_app_user(auth, "Requesting an app"))
    request = app_requests.clean(body.app, body.use, body.url)
    app_requests.send(request, workspace=auth.organization.name, organization_id=auth.organization.id,
                      email=user.email if user else None)
    return {"sent": True, "app": request["app"]}


@router.post("/webhooks/stripe", include_in_schema=False)
async def stripe_webhook(request: Request, db: Session = Depends(get_db)):
    """No bearer auth: authenticity comes from the webhook signature."""
    payload = await request.body()
    event = stripe_gateway.parse_event(payload, request.headers.get("stripe-signature", ""))
    return stripe_gateway.handle_event(db, event)



class SpendGuardRequest(BaseModel):
    enabled: bool
    daily_limit: str = "25"
    per_run_limit: str | None = None


class EmailAlertsRequest(BaseModel):
    mode: str


@router.get("/email-alerts", tags=["loops"])
def get_email_alerts(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The one email a day about what the workspace's agents did: on (daily) or off, and for an
    admin the address it goes to."""
    from .. import loops as loops_mod
    out = loops_mod.emails_status(db, auth.organization.id)
    if not team.is_admin(db, auth):
        out.pop("to", None)
    return out


@router.post("/email-alerts", tags=["loops"])
def set_email_alerts(body: EmailAlertsRequest, auth: AuthContext = Depends(get_auth),
                     db: Session = Depends(get_db)):
    """Switch the daily email on (mode: daily) or off (mode: off)."""
    from .. import loops as loops_mod
    team.require_admin(db, auth, "Changing the email alerts")
    return loops_mod.set_emails_mode(db, auth.organization.id, body.mode)


@router.get("/spend-guard", tags=["wallet"])
def get_spend_guard(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The organization's daily cap and what today's runs have used (UTC day)."""
    return guards.status(db, auth.organization.id)


@router.post("/spend-guard", tags=["wallet"])
def set_spend_guard(body: SpendGuardRequest, auth: AuthContext = Depends(get_auth),
                    db: Session = Depends(get_db)):
    """Switch the daily cap on or off. Once today's settled charges plus open
    holds would exceed it, new runs end as `blocked` with error budget_exceeded
    instead of executing. Resets at 00:00 UTC."""
    team.require_admin(db, auth, "Changing the spend guard")
    per_run = ...
    if "per_run_limit" in body.model_fields_set:
        per_run = billing.to_micro(body.per_run_limit) if body.per_run_limit else None
    guards.set_guard(db, auth.organization.id, body.enabled, billing.to_micro(body.daily_limit),
                     per_run_limit_micro=per_run)
    return guards.status(db, auth.organization.id)



@router.get("/api-keys", tags=["keys"])
def list_keys(days: int = 30, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Every key with what it spent over the window: one grouped query over
    the run log, so a key per agent (or per tool) is a usage report per agent."""
    rows = db.query(ApiKey).filter_by(organization_id=auth.organization.id).all()
    days = max(1, min(int(days), 365))
    since = datetime.now(timezone.utc) - timedelta(days=days)
    usage = {kid: (n, charged) for kid, n, charged in db.query(
        ApiRun.api_key_id, func.count(ApiRun.id), func.coalesce(func.sum(ApiRun.charged_micro), 0)).filter(
        ApiRun.organization_id == auth.organization.id, ApiRun.created_at >= since).group_by(ApiRun.api_key_id).all()}
    no_key = usage.get(None, (0, 0))
    makers = {k.created_by_user_id for k in rows if k.created_by_user_id}
    made_by = dict(db.query(User.id, User.email).filter(User.id.in_(makers)).all()) if makers else {}
    return {"usage_days": days,
            "no_key_usage": {"runs": no_key[0], "charged": billing.from_micro(int(no_key[1]))},
            "items": [{
        "id": k.id, "name": k.name, "environment": k.environment,
        "display": f"{k.key_prefix}...{k.display_suffix}",
        "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
        "revoked": k.revoked_at is not None,
        "created_at": k.created_at.isoformat(),
        "created_by": made_by.get(k.created_by_user_id),
        "usage": {"runs": usage.get(k.id, (0, 0))[0],
                  "charged": billing.from_micro(int(usage.get(k.id, (0, 0))[1]))},
    } for k in rows]}


class CreateKeyRequest(BaseModel):
    name: str = "unnamed key"
    environment: str = "live"


@router.post("/api-keys", tags=["keys"])
def create_key(body: CreateKeyRequest, auth: AuthContext = Depends(get_auth),
               db: Session = Depends(get_db)):
    """Mint a key. A signed-in person only (the dashboard, or RouterGrowth's own
    app): a key that could mint keys would outlive its own revocation."""
    user_id = session_or_own_app_user(auth, "Creating an API key")
    if body.environment not in ("test", "live"):
        raise err("invalid_request", "environment must be 'test' or 'live'.")
    if body.environment == "test" and get_settings().app_env == "production":
        raise err("invalid_request",
                  "Test keys are not available on production; mint a live key.")
    raw = generate_api_key(body.environment)
    env, prefix, suffix = key_parts(raw)
    key = ApiKey(organization_id=auth.organization.id, environment=env, key_prefix=prefix,
                 key_hash=hash_api_key(raw), display_suffix=suffix, name=body.name,
                 created_by_user_id=user_id)
    db.add(key)
    db.commit()
    return {"id": key.id, "api_key": raw, "note": "Store this key now: it is shown only once."}



@router.get("/email/inboxes", tags=["email"])
def list_email_inboxes(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Sending domains and inboxes this workspace owns, as recorded when
    they were created: the free answer to "which inbox do I already have?"
    Includes registered domains so the dashboard can show purchases that
    have not yet been connected for email. No provider calls are made."""
    from ..adapters.agentmail import PRICING, RENEWAL_DAYS, registry_listing
    from ..executor import ResourceStore
    from ..ops.agentmail import LIST_MICRO

    listing = registry_listing(ResourceStore(db, auth.organization.id, "agentmail"))
    listing["registered_domains"] = [
        {"domain": row["name"], "expires_at": (row.get("meta") or {}).get("expires") or ""}
        for row in ResourceStore(db, auth.organization.id, "namecom").list("registered_domain")
    ]
    if listing["registered_domains"] and not listing["domains"] and not listing["inboxes"]:
        listing["next_step"] = "You own a domain. Connect it with email.domain and verify its DNS records, then create an inbox with email.inbox."
    bps = pricing.workspace_markup_bps(db, auth.organization.id)
    ws = lambda micro: money(pricing.at_workspace_markup(micro, bps))
    listing["prices"] = {
        **{kind: {"amount": ws(LIST_MICRO[kind]), "currency": "USD", "period_days": RENEWAL_DAYS}
           for kind in ("domain", "inbox")},
        "send": {"amount": ws(PRICING["email.send"]["base"]), "currency": "USD", "per": "email"},
    }
    return listing


class ConnectLinkedInBody(BaseModel):
    name: str = Field(default="main", max_length=60)
    return_url: str | None = Field(default=None, max_length=500)


def _linkedin_adapter(db: Session, organization_id: str):
    from ..adapters.unipile import UnipileAdapter
    from ..executor import ResourceStore

    if not (get_settings().unipile_dsn and get_settings().unipile_api_key):
        raise err("provider_not_available", "LinkedIn and Instagram connections are not enabled on this environment.")
    adapter = UnipileAdapter(0)
    adapter.context = {"organization_id": organization_id, "resources": ResourceStore(db, organization_id, "unipile")}
    return adapter


def _list_accounts(network_key: str, auth: AuthContext, db: Session) -> dict:
    from ..adapters.unipile import NETWORKS, RENEWAL_DAYS, registry_listing
    from ..executor import ResourceStore
    from ..ops import linkedin as seats

    store = ResourceStore(db, auth.organization.id, "unipile")
    _refresh_syncing(db, auth.organization.id, NETWORKS[network_key], store)
    listing = registry_listing(store, NETWORKS[network_key])
    seat = {"amount": money(seats.charge_micro(db, auth.organization.id)), "currency": "USD", "period_days": RENEWAL_DAYS}
    net = NETWORKS[network_key]
    planned = seats.on_plan(db, auth.organization.id)
    note = seats.trial_note(db, auth.organization.id, net, listing["accounts"])
    if note:
        listing["next_step"] = f"{listing['next_step']} {note}"
    return {"items": listing["accounts"], **listing, "seat_price": seat,
            "can_connect": seats.may_connect(db, auth.organization.id, net["kind"]),
            "trial": {"available": not planned and seats.trial_open(db, auth.organization.id, net["kind"]),
                      "days": seats.TRIAL_DAYS}}


def _refresh_syncing(db: Session, organization_id: str, net: dict, store) -> None:
    """Ask Unipile again about logins recorded while it was still syncing them.
    The sign-in callback saves CONNECTING when a fresh account has not finished
    its first sync, and nothing else refreshed it for the dashboard, which then
    showed a working login as one that needed reconnecting (2026-11-09).
    Best effort: an upstream hiccup keeps the recorded status."""
    import httpx

    from ..adapters.unipile import PENDING

    rows = [r for r in store.list(net["kind"])
            if (r.get("meta") or {}).get("status") == "CONNECTING" and not str(r["external_id"]).startswith(PENDING)]
    if not rows:
        return
    try:
        adapter = _linkedin_adapter(db, organization_id)
    except Exception:
        return
    for r in rows:
        try:
            code, account = adapter._call("GET", f"/accounts/{r['external_id']}")
        except httpx.HTTPError:
            continue
        if code < 400 and str(account.get("id") or "") == str(r["external_id"]):
            store.put(net["kind"], r["name"], r["external_id"], adapter._meta(account, adapter._status(account), r.get("meta")))


def _connect_account(network_key: str, body: ConnectLinkedInBody, auth: AuthContext, db: Session) -> dict:
    from ..adapters.unipile import NETWORKS

    label = NETWORKS[network_key]["label"]
    session_or_own_app_user(auth, f"Connecting a {label} account")
    if body.return_url:
        from urllib.parse import urlsplit

        expected = urlsplit(return_base(auth))
        supplied = urlsplit(body.return_url)
        if (supplied.scheme, supplied.netloc) != (expected.scheme, expected.netloc):
            raise err("invalid_request", "return_url must use the RouterGrowth dashboard origin.")
    adapter = _linkedin_adapter(db, auth.organization.id)
    capability = f"{network_key}.account"
    payload = adapter.validate_input(capability, body.model_dump(exclude_none=True))
    response = adapter.execute(capability, payload, None)
    outcome = adapter.classify(capability, response)
    if outcome.kind != "succeeded":
        raise err("provider_error", outcome.detail or "Unipile could not issue a connect link.")
    return adapter.normalize(capability, response)


def _disconnect_account(network_key: str, name: str, auth: AuthContext, db: Session) -> dict:
    from ..adapters.unipile import NETWORKS, PENDING, account_label

    net = NETWORKS[network_key]
    session_or_own_app_user(auth, f"Disconnecting a {net['label']} account")
    label = account_label(name)
    row = (db.query(OrganizationResource)
           .filter_by(organization_id=auth.organization.id, provider="unipile",
                      kind=net["kind"], name=label).first())
    if row is None:
        raise err("invalid_request", f"No {net['label']} account named '{label}' in this workspace.")
    access.require_account(db, row)
    if not str(row.external_id).startswith(PENDING):
        adapter = _linkedin_adapter(db, auth.organization.id)
        code, upstream = adapter._call("DELETE", f"/accounts/{row.external_id}")
        if code >= 400 and code != 404:
            raise err("provider_error", "Unipile could not disconnect the account; the local record was kept "
                      "so the seat is not silently left billing upstream.",
                      {"provider_status": code, "provider_detail": str(upstream.get("detail") or "")[:160]})
        from ..ops import linkedin as seats

        kept = seats.keep_paid_month(db, row)
    else:
        kept = None
    access.forget(db, access.ACCOUNT, row.id)
    db.delete(row)
    db.commit()
    return {"name": label, "disconnected": True, "paid_through_kept": kept.isoformat() if kept else ""}


@router.get("/linkedin/accounts", tags=["linkedin"])
def list_linkedin_accounts(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """LinkedIn accounts this workspace has connected, pending links included:
    how many, which profile each one is, and the name to pass as account_id.
    Same payload as the linkedin.accounts capability (which also refreshes
    each status from the provider), without a run record. Each connected
    account rents a seat on the platform's Unipile subscription and is
    charged monthly until it is disconnected."""
    return _list_accounts("linkedin", auth, db)


@router.post("/linkedin/accounts", tags=["linkedin"])
def connect_linkedin_account(body: ConnectLinkedInBody, auth: AuthContext = Depends(get_auth),
                             db: Session = Depends(get_db)):
    """Mint a hosted sign-in link for a LinkedIn account. The holder signs in
    on Unipile's page, so no LinkedIn credential ever reaches RouterGrowth.
    Free: the account is charged monthly once it is actually connected."""
    return _connect_account("linkedin", body, auth, db)


@router.delete("/linkedin/accounts/{name}", tags=["linkedin"])
def disconnect_linkedin_account(name: str, auth: AuthContext = Depends(get_auth),
                                db: Session = Depends(get_db)):
    """Disconnect an account: it is removed from the Unipile subscription and
    stops being charged. The LinkedIn account itself is untouched."""
    return _disconnect_account("linkedin", name, auth, db)


@router.get("/instagram/accounts", tags=["instagram"])
def list_instagram_accounts(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Instagram accounts this workspace has connected, pending links included.
    Same payload as the instagram.accounts capability, without a run record."""
    return _list_accounts("instagram", auth, db)


@router.post("/instagram/accounts", tags=["instagram"])
def connect_instagram_account(body: ConnectLinkedInBody, auth: AuthContext = Depends(get_auth),
                              db: Session = Depends(get_db)):
    """Mint a hosted sign-in link for an Instagram account. The holder signs in
    on Unipile's page, two-factor included; no Instagram credential ever
    reaches RouterGrowth. Free until the account is actually connected."""
    return _connect_account("instagram", body, auth, db)


@router.delete("/instagram/accounts/{name}", tags=["instagram"])
def disconnect_instagram_account(name: str, auth: AuthContext = Depends(get_auth),
                                 db: Session = Depends(get_db)):
    """Disconnect an Instagram account: removed from the Unipile subscription,
    no longer charged. The Instagram account itself is untouched."""
    return _disconnect_account("instagram", name, auth, db)


@router.get("/whatsapp/accounts", tags=["whatsapp"])
def list_whatsapp_accounts(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """List this workspace's WhatsApp accounts, including pending connections."""
    return _list_accounts("whatsapp", auth, db)


@router.post("/whatsapp/accounts", tags=["whatsapp"])
def connect_whatsapp_account(body: ConnectLinkedInBody, auth: AuthContext = Depends(get_auth),
                             db: Session = Depends(get_db)):
    """Connect WhatsApp through the hosted QR/pairing flow; the connected seat is billed monthly."""
    return _connect_account("whatsapp", body, auth, db)


@router.delete("/whatsapp/accounts/{name}", tags=["whatsapp"])
def disconnect_whatsapp_account(name: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Release the connected WhatsApp seat without deleting the WhatsApp account."""
    return _disconnect_account("whatsapp", name, auth, db)


_MAILBOXES = {"gmail": ("googlemail", "GoogleMailAdapter", "Gmail"),
              "outlook": ("outlook", "OutlookAdapter", "Microsoft mailbox")}


def _mailbox_adapter(ns: str, auth: AuthContext, db: Session):
    import importlib

    from ..executor import ResourceStore

    module, cls, _ = _MAILBOXES[ns]
    adapter = getattr(importlib.import_module(f"..adapters.{module}", __package__), cls)(0)
    adapter.context = {"organization_id": auth.organization.id,
                       "resources": ResourceStore(db, auth.organization.id, module)}
    return adapter


def _mailbox(ns: str, auth: AuthContext, db: Session, payload: dict) -> dict:
    """<ns>.account on the mailbox's adapter (Composio: app/adapters/googlemail.py, outlook.py),
    for the dashboard and the app: the same answer as the capability, without a run record."""
    label = _MAILBOXES[ns][2]
    if not get_settings().composio_api_key:
        raise err("provider_not_available", f"{label} connections are not enabled on this environment.")
    adapter = _mailbox_adapter(ns, auth, db)
    response = adapter.execute(f"{ns}.account", adapter.validate_input(f"{ns}.account", payload), None)
    outcome = adapter.classify(f"{ns}.account", response)
    if outcome.kind != "succeeded":
        raise err("provider_error", outcome.detail or f"The {label} connection could not be reached.")
    out = adapter.normalize(f"{ns}.account", response)
    db.commit()
    return out


def _gmail(auth: AuthContext, db: Session, payload: dict) -> dict:
    return _mailbox("gmail", auth, db, payload)


def _mailbox_accounts(ns: str, auth: AuthContext, db: Session) -> dict:
    """Read from the registry; only a connection still waiting for its sign-in is asked about
    upstream, so the page shows it connected as soon as the person has approved."""
    import httpx

    adapter = _mailbox_adapter(ns, auth, db)
    if get_settings().composio_api_key:
        for row in adapter.context["resources"].list(adapter.KIND):
            if (row.get("meta") or {}).get("status") == "PENDING":
                try:
                    adapter._refresh(row)
                except httpx.HTTPError:
                    pass
        db.commit()
    listing = adapter._listing(refresh=False)
    for row in listing["accounts"]:
        row["username"] = row.get("mailbox") or ""
    return {"items": listing["accounts"], **listing,
            "seat_price": {"amount": money(0), "currency": "USD", "period_days": 0},
            "can_connect": True, "trial": {"available": False, "days": 0}}


@router.get("/gmail/accounts", tags=["gmail"])
def list_gmail_accounts(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """List this workspace's Gmail accounts, including pending connections. A connected
    Gmail account has no monthly price and needs no plan: sends and reads bill per call."""
    return _mailbox_accounts("gmail", auth, db)


@router.post("/gmail/accounts", tags=["gmail"])
def connect_gmail_account(body: ConnectLinkedInBody, auth: AuthContext = Depends(get_auth),
                          db: Session = Depends(get_db)):
    """Authorize an existing Gmail or Google Workspace mailbox through Google's own sign-in, on a hosted page."""
    session_or_own_app_user(auth, "Connecting a Gmail account")
    out = _gmail(auth, db, body.model_dump(exclude_none=True))
    return {**out, "username": out.get("mailbox") or ""}


@router.delete("/gmail/accounts/{name}", tags=["gmail"])
def disconnect_gmail_account(name: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Remove the Gmail connection without touching the Google mailbox."""
    session_or_own_app_user(auth, "Disconnecting a Gmail account")
    out = _gmail(auth, db, {"name": name, "disconnect": True})
    return {"name": out.get("name") or name, "disconnected": True, "paid_through_kept": ""}


@router.get("/outlook/accounts", tags=["outlook"])
def list_outlook_accounts(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """List this workspace's Outlook and Microsoft 365 mailboxes, including pending connections.
    A connected mailbox has no monthly price and needs no plan: sends and reads bill per call."""
    return _mailbox_accounts("outlook", auth, db)


@router.post("/outlook/accounts", tags=["outlook"])
def connect_outlook_account(body: ConnectLinkedInBody, auth: AuthContext = Depends(get_auth),
                            db: Session = Depends(get_db)):
    """Authorize an existing Outlook or Microsoft 365 mailbox through Microsoft's own sign-in, on a hosted page."""
    session_or_own_app_user(auth, "Connecting a Microsoft mailbox")
    out = _mailbox("outlook", auth, db, body.model_dump(exclude_none=True))
    return {**out, "username": out.get("mailbox") or ""}


@router.delete("/outlook/accounts/{name}", tags=["outlook"])
def disconnect_outlook_account(name: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Remove the connection without touching the Microsoft mailbox."""
    session_or_own_app_user(auth, "Disconnecting a Microsoft mailbox")
    out = _mailbox("outlook", auth, db, {"name": name, "disconnect": True})
    return {"name": out.get("name") or name, "disconnected": True, "paid_through_kept": ""}


@router.post("/webhooks/unipile/{signature}", tags=["linkedin"], include_in_schema=False)
def unipile_account_webhook(signature: str, body: dict, db: Session = Depends(get_db)):
    """Unipile calls this when a hosted sign-in completes. The signature binds
    the callback to a link this server minted; the account id inside is only
    trusted once the name it carries matches that signature.

    Unipile calls once and does not retry, so every outcome is logged, and a
    callback that cannot be completed on the spot leaves the account id on
    the pending row (candidate_account_id) for linkedin.account and
    linkedin.accounts to finish from."""
    import hmac as _hmac
    import logging
    import time

    import httpx

    from ..adapters.unipile import KINDS, PENDING, network_for_kind, notify_signature

    log = logging.getLogger("routergrowth.unipile")
    name = str(body.get("name") or "").strip()
    account_id = str(body.get("account_id") or "").strip()
    status = str(body.get("status") or "").strip().upper()
    if not name or not account_id or not _hmac.compare_digest(notify_signature(name), signature):
        log.warning("hosted-auth callback refused: bad signature (name=%r account=%r status=%r)", name, account_id, status)
        raise err("invalid_request", "Unrecognized callback.")
    row = (db.query(OrganizationResource)
           .filter(OrganizationResource.provider == "unipile", OrganizationResource.kind.in_(KINDS),
                   OrganizationResource.external_id == PENDING + name).first())
    if row is None:
        row = next((r for r in db.query(OrganizationResource)
                    .filter(OrganizationResource.provider == "unipile", OrganizationResource.kind.in_(KINDS),
                            OrganizationResource.external_id == account_id).all()), None)
        if row is None:
            log.warning("hosted-auth callback ignored: no row for name=%s account=%s status=%s", name, account_id, status)
            return {"applied": False}
    if status not in ("CREATION_SUCCESS", "RECONNECTED"):
        log.warning("hosted-auth callback ignored: status=%s name=%s account=%s", status, name, account_id)
        return {"applied": False}
    net = network_for_kind(row.kind)
    adapter = _linkedin_adapter(db, row.organization_id)
    pending = str(row.external_id).startswith(PENDING)

    def fetch() -> tuple[int, dict]:
        try:
            return adapter._call("GET", f"/accounts/{account_id}")
        except httpx.HTTPError:
            return 599, {}

    code, account = fetch()
    if code >= 500 or code == 429:
        if pending:
            row.meta = {**dict(row.meta or {}), "candidate_account_id": account_id}
            db.commit()
        log.warning("hosted-auth callback deferred: account lookup answered %s (name=%s account=%s)", code, name, account_id)
        return {"applied": False, "deferred": True}
    if code >= 400 or str(account.get("id") or "") != account_id \
            or str(account.get("type") or "").upper() != net["type"]:
        log.warning("hosted-auth callback refused: account mismatch (code=%s name=%s account=%s)", code, name, account_id)
        raise err("invalid_request", f"Unipile callback account did not match the pending {net['label']} connection.")
    owner = (db.query(OrganizationResource)
             .filter(OrganizationResource.provider == "unipile",
                     OrganizationResource.kind == row.kind,
                     OrganizationResource.external_id == account_id,
                     OrganizationResource.id != row.id).first())
    if owner is not None:
        log.warning("hosted-auth callback refused: account %s already belongs to another workspace", account_id)
        raise err("invalid_request", f"This {net['label']} account is already connected to another workspace.")
    account_status = adapter._status(account)
    for _ in range(2):
        if account_status != "CONNECTING":
            break
        time.sleep(2)
        again_code, again = fetch()
        if again_code < 400 and str(again.get("id") or "") == account_id:
            account, account_status = again, adapter._status(again)
    meta = adapter._meta(account, account_status, dict(row.meta or {}))
    meta.update({"hosted_name": name, "connected_via": status})
    meta.pop("link_expires_at", None)
    if pending:
        from ..ops import linkedin as seats

        twin = seats.live_twin(db, row.organization_id, row.kind, meta, exclude_id=row.id, exclude_external=account_id)
        if twin is not None:
            _drop_duplicate_login(db, adapter, row, account_id, twin, log)
            return {"applied": False, "duplicate_of": twin.name}
    row.external_id, row.meta = account_id, meta
    db.commit()
    log.info("hosted-auth callback applied: org=%s %s=%s account=%s status=%s", row.organization_id, row.kind, row.name,
             account_id, account_status)
    _charge_first_seat(db, row.organization_id, row.kind, row.name, log)
    return {"applied": True}


def _drop_duplicate_login(db: Session, adapter, row: OrganizationResource, account_id: str,
                          twin: OrganizationResource, log) -> None:
    """A second Unipile account for a person this workspace already has a seat
    for: delete it upstream and drop the pending row, so it never holds or
    pays a seat. A delete Unipile refuses is logged with the id to remove by hand."""
    import httpx

    try:
        code, _ = adapter._call("DELETE", f"/accounts/{account_id}")
    except httpx.HTTPError:
        code = 599
    if code >= 400 and code != 404:
        log.error("duplicate login NOT removed at Unipile (answered %s): delete account %s by hand", code, account_id)
    log.warning("hosted-auth callback: duplicate login org=%s %s=%s is the same person as \"%s\" (%s); "
                "new account %s removed, nothing charged", row.organization_id, row.kind, row.name, twin.name,
                twin.external_id, account_id)
    db.delete(row)
    db.commit()


def _charge_first_seat(db: Session, organization_id: str, kind: str, name: str, log) -> None:
    """The connected account's first month, charged now rather than on the
    next hourly sweep. The account is already linked: a charge that fails
    here is retried by the sweep, never undone by the callback."""
    from ..ops import linkedin as seats

    try:
        charged = seats.charge_on_connect(db, organization_id, kind, name)
    except Exception:
        db.rollback()
        log.exception("first seat charge failed: org=%s %s=%s", organization_id, kind, name)
        return
    if charged:
        log.info("first seat charge: org=%s %s=%s %s", organization_id, kind, name, charged["result"])


@router.delete("/api-keys/{key_id}", tags=["keys"])
def revoke_key(key_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    key = db.get(ApiKey, key_id)
    if key is None or key.organization_id != auth.organization.id:
        raise err("invalid_request", f"Key '{key_id}' was not found for this organization.")
    if key.created_by_user_id is None or key.created_by_user_id != team.caller_user_id(auth):
        team.require_admin(db, auth, "Revoking a teammate's key")
    key.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"id": key.id, "revoked": True}
