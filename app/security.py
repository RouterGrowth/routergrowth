import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone

from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session

from . import access, whitelabel
from .config import get_settings
from .db import get_db
from .errors import err
from .models import ApiKey, DashboardSession, OAuthToken, Organization, OrganizationMembership


def generate_api_key(environment: str) -> str:
    prefix = "rg_live_" if environment == "live" else "rg_test_"
    return prefix + secrets.token_urlsafe(24)


def generate_session_token() -> str:
    return "rg_sess_" + secrets.token_urlsafe(32)



def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(hash_b64)
    except (ValueError, TypeError):
        return False
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return hmac.compare_digest(digest, expected)


def hash_api_key(raw_key: str) -> str:
    secret = get_settings().api_key_hash_secret.encode()
    return hmac.new(secret, raw_key.encode(), hashlib.sha256).hexdigest()


def key_parts(raw_key: str) -> tuple[str, str, str]:
    """Return (environment, prefix, display_suffix). Full key is shown once."""
    if raw_key.startswith("rg_live_"):
        env, prefix = "live", "rg_live_"
    elif raw_key.startswith("rg_test_"):
        env, prefix = "test", "rg_test_"
    else:
        raise err("invalid_api_key", "API keys must start with rg_test_ or rg_live_.")
    return env, prefix, raw_key[-4:]


class AuthContext:
    """Caller identity: an API key (programmatic) or a dashboard session
    (browser sign-in). api_key is None for sessions; session is None for keys."""

    def __init__(self, organization: Organization, api_key: ApiKey | None = None,
                 session: DashboardSession | None = None,
                 oauth_token: OAuthToken | None = None):
        self.organization = organization
        self.api_key = api_key
        self.session = session
        self.oauth_token = oauth_token
        self.surface = "rest"
        if api_key is not None:
            self.environment = api_key.environment
        elif oauth_token is not None:
            self.environment = "live"
        else:
            self.environment = "live" if get_settings().app_env == "production" else "test"

    @property
    def credential(self) -> str:
        """key:<id> | oauth:<client_id> | session, stored on runs and feedback."""
        if self.api_key is not None:
            return f"key:{self.api_key.id}"
        if self.oauth_token is not None:
            return f"oauth:{self.oauth_token.client_id}"
        return "session"


def _oauth_auth(db: Session, raw: str) -> AuthContext:
    """Resolve an OAuth access token (rg_oauth_…) minted for an MCP connector.

    Acts in the live environment: OAuth connectors run production growth calls,
    never the sandbox. Expired tokens fail with the same code an MCP client
    turns into a silent token refresh."""
    now = datetime.now(timezone.utc)
    rec = db.query(OAuthToken).filter(OAuthToken.access_token_hash == hash_api_key(raw)).first()
    if rec is None or rec.revoked_at is not None:
        raise err("invalid_api_key", "This authorization is unknown or was revoked. Reconnect the app.")
    expires = rec.expires_at if rec.expires_at.tzinfo else rec.expires_at.replace(tzinfo=timezone.utc)
    if expires < now:
        raise err("invalid_api_key", "This access token has expired. The app should refresh it.")
    org = db.get(Organization, rec.organization_id)
    if org is None:
        raise err("invalid_api_key", "This authorization is not attached to an organization.")
    rec.last_used_at = now
    db.commit()
    return AuthContext(org, oauth_token=rec)


def _session_auth(db: Session, raw: str) -> AuthContext:
    now = datetime.now(timezone.utc)
    rec = db.query(DashboardSession).filter(
        DashboardSession.token_hash == hash_api_key(raw)).first()
    if rec is None or rec.revoked_at is not None:
        raise err("invalid_api_key", "This session is unknown or signed out. Sign in again.")
    expires = rec.expires_at if rec.expires_at.tzinfo else rec.expires_at.replace(tzinfo=timezone.utc)
    if expires < now:
        raise err("invalid_api_key", "This session has expired. Sign in again.")
    org = db.get(Organization, rec.organization_id)
    if org is None:
        raise err("invalid_api_key", "This session is not attached to an organization.")
    if db.query(OrganizationMembership.id).filter_by(organization_id=org.id, user_id=rec.user_id).first() is None:
        raise err("invalid_api_key", "You are no longer a member of this workspace. Sign in again.")
    rec.last_used_at = now
    db.commit()
    return AuthContext(org, session=rec)


OAUTH_ALLOWED: tuple[tuple[str, str], ...] = (
    ("POST", "/v1/inspect"),
    ("POST", "/v1/run"),
    ("GET", "/v1/runs"),
    ("GET", "/v1/runs/"),
    ("POST", "/v1/runs/"),
    ("GET", "/v1/wallet"),
    ("GET", "/v1/wallet/transactions"),
    ("GET", "/v1/spend-guard"),
    ("GET", "/v1/auth/whoami"),
    ("GET", "/v1/events"),
)


FIRST_PARTY_OAUTH_ALLOWED: tuple[tuple[str, str], ...] = (
    ("POST", "/v1/auth/verify-email/send"),
    ("POST", "/v1/auth/verify-email/confirm"),
    ("POST", "/v1/auth/profile"),
    ("POST", "/v1/usage/model"),
    ("POST", "/v1/replies/judge"),
    ("GET", "/v1/chat/access"),
    ("GET", "/v1/workspaces"),
    ("GET", "/v1/team"),
    ("GET", "/v1/team/access"),
    ("GET", "/v1/plan"), ("POST", "/v1/plan"), ("POST", "/v1/plan/cancel"), ("POST", "/v1/plan/portal"),
    ("POST", "/v1/wallet/topups/checkout"),
    ("GET", "/v1/wallet/auto-topup"), ("POST", "/v1/wallet/auto-topup"),
    ("GET", "/v1/wallet/invoices"),
    ("POST", "/v1/spend-guard"),
    ("GET", "/v1/email-alerts"), ("POST", "/v1/email-alerts"),
    ("GET", "/v1/api-keys"), ("POST", "/v1/api-keys"),
    ("GET", "/v1/connected-apps"),
    ("GET", "/v1/email/inboxes"),
    *((method, f"/v1/{network}/accounts") for network in ("linkedin", "instagram", "whatsapp", "gmail")
      for method in ("GET", "POST")),
    ("GET", "/v1/webhooks"), ("POST", "/v1/webhooks"),
    ("GET", "/v1/referrals"),
    ("GET", "/v1/rewards/reviews"),
    ("POST", "/v1/apps/requests"),
    ("GET", "/v1/assistant"), ("POST", "/v1/assistant/messages"),
    ("POST", "/v1/team/invites"),
)
FIRST_PARTY_OAUTH_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("PUT", re.compile(r"/v1/tables/[^/]+/owner")),
    ("GET", re.compile(r"/v1/wallet/invoices/[^/]+")),
    ("GET", re.compile(r"/v1/assistant/conversations/[^/]+")),
    ("DELETE", re.compile(r"/v1/api-keys/[^/]+")),
    ("DELETE", re.compile(r"/v1/connected-apps/[^/]+")),
    ("DELETE", re.compile(r"/v1/(linkedin|instagram|whatsapp|gmail)/accounts/[^/]+")),
    ("PATCH", re.compile(r"/v1/webhooks/[^/]+")),
    ("DELETE", re.compile(r"/v1/webhooks/[^/]+")),
    ("POST", re.compile(r"/v1/webhooks/[^/]+/test")),
    ("POST", re.compile(r"/v1/rewards/reviews/[^/]+")),
    ("DELETE", re.compile(r"/v1/team/invites/[^/]+")),
    ("PATCH", re.compile(r"/v1/team/members/[^/]+")),
    ("DELETE", re.compile(r"/v1/team/members/[^/]+")),
    ("PUT", re.compile(r"/v1/team/access/(account|list)/[^/]+")),
)


def first_party_clients() -> set[str]:
    """RouterGrowth's own apps (settings.first_party_oauth_clients)."""
    return {c.strip() for c in get_settings().first_party_oauth_clients.split(",") if c.strip()}


def oauth_may(method: str, path: str, first_party: bool = False) -> bool:
    if first_party and ((method, path) in FIRST_PARTY_OAUTH_ALLOWED or any(
            method == allowed and pattern.fullmatch(path) for allowed, pattern in FIRST_PARTY_OAUTH_PATTERNS)):
        return True
    for allowed_method, prefix in OAUTH_ALLOWED:
        if method != allowed_method:
            continue
        if path == prefix or (prefix.endswith("/") and path.startswith(prefix)):
            return True
    return False


def get_auth(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
    request: Request = None,
) -> AuthContext:
    auth = _authenticate(authorization, db, request)
    access.set_actor(db, auth.session.user_id if auth.session is not None
                     else auth.oauth_token.user_id if auth.oauth_token is not None
                     else auth.api_key.created_by_user_id if auth.api_key is not None else None)
    if request is not None and whitelabel.applies(auth):
        request.state.whitelabel = True
    return auth


def _authenticate(authorization: str | None, db: Session, request: Request | None) -> AuthContext:
    if not authorization or not authorization.startswith("Bearer "):
        raise err("invalid_api_key", "Provide an API key: Authorization: Bearer rg_live_...")
    raw = authorization.removeprefix("Bearer ").strip()
    if raw.startswith("rg_sess_"):
        return _session_auth(db, raw)
    if raw.startswith("rg_oauth_"):
        auth = _oauth_auth(db, raw)
        if auth.oauth_token.scope in ("goss", "goss_social"):
            expected = get_settings().public_api_url.rstrip("/") + "/v1"
            allowed = request is not None and (
                (request.method == "GET" and request.url.path in ("/v1/auth/whoami", "/v1/wallet")) or
                (request.method == "GET" and request.url.path.startswith("/v1/runs/")) or
                (request.method == "POST" and request.url.path == "/v1/run") or
                (auth.oauth_token.scope == "goss_social" and request.method == "POST" and request.url.path == "/v1/goss/checkout"))
            if not allowed or auth.oauth_token.resource != expected:
                raise err("forbidden", "Goss authorization only permits its limited REST workflow.")
        if auth.oauth_token.scope == "chorus":
            allowed = request is not None and (
                (request.method == "GET" and request.url.path in ("/v1/auth/whoami", "/v1/wallet")) or
                (request.method == "GET" and request.url.path.startswith("/v1/runs/")) or
                (request.method == "POST" and request.url.path in ("/v1/inspect", "/v1/run")))
            if not allowed or auth.oauth_token.resource != get_settings().public_api_url.rstrip("/") + "/v1":
                raise err("forbidden", "Chorus authorization only permits its limited REST workflow.")
        if request is not None and request.url.path.startswith("/v1") \
                and not oauth_may(request.method, request.url.path,
                                  auth.oauth_token.client_id in first_party_clients()) \
                and not (auth.oauth_token.scope == "goss_social" and request.method == "POST" and request.url.path == "/v1/goss/checkout"):
            raise err("forbidden",
                      "A connected app can discover, inspect, run, list runs and read the balance. "
                      "Account settings (keys, top-ups, passwords) need your dashboard session.")
        return auth
    record = db.query(ApiKey).filter(ApiKey.key_hash == hash_api_key(raw)).first()
    if record is None or record.revoked_at is not None:
        raise err("invalid_api_key", "This API key is unknown or has been revoked.")
    if record.expires_at is not None:
        expires = record.expires_at if record.expires_at.tzinfo else record.expires_at.replace(tzinfo=timezone.utc)
        if expires < datetime.now(timezone.utc):
            if whitelabel.key_applies(db, record):
                raise err("invalid_api_key", f"This API key expired on {expires.date().isoformat()}.")
            raise err("invalid_api_key",
                      f"This API key expired on {expires.date().isoformat()}. Sign in at "
                      f"{get_settings().public_web_url.rstrip('/')}/dashboard to create a new one.")
    org = db.get(Organization, record.organization_id)
    if org is None:
        raise err("invalid_api_key", "This API key is not attached to an organization.")
    record.last_used_at = datetime.now(timezone.utc)
    db.commit()
    return AuthContext(org, api_key=record)


def session_or_own_app_user(auth: "AuthContext", action: str) -> str:
    """The signed-in person's user id, for the few account actions open to a
    dashboard session and to RouterGrowth's own apps (FIRST_PARTY_OAUTH_ALLOWED)."""
    if auth.session is not None:
        return auth.session.user_id
    if auth.oauth_token is not None and auth.oauth_token.client_id in first_party_clients():
        return auth.oauth_token.user_id
    require_session(auth, action)
    raise AssertionError("require_session raises for anything but a session")


def own_app(auth: "AuthContext") -> bool:
    """Whether the request comes from RouterGrowth's own app, signed in as a person."""
    return auth.oauth_token is not None and auth.oauth_token.client_id in first_party_clients()


def return_base(auth: "AuthContext") -> str:
    """Where a hosted page (Stripe, an account sign-in) sends the person back:
    the app when they came from it, the dashboard otherwise."""
    settings = get_settings()
    return (settings.chat_url if own_app(auth) else settings.public_web_url).rstrip("/")


def require_session(auth: "AuthContext", action: str) -> None:
    """Account-level actions need a browser sign-in: an API key that could
    mint keys or switch on card top-ups would outlive its own revocation and
    turn a leaked key into a standing charge on the saved card."""
    if auth.session is None:
        raise err("forbidden",
                  f"{action} needs a dashboard session (sign in at "
                  f"{get_settings().public_web_url.rstrip('/')}/dashboard); API keys and connected "
                  f"apps cannot do it.")
