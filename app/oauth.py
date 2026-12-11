"""OAuth 2.1 authorization server for MCP connectors (claude.ai and others)."""

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .config import get_settings
from .db import get_db
from .errors import err
from . import first_run, onboarding, team
from .models import OAuthAuthorizationCode, OAuthClient, OAuthToken, Organization, User
from .security import AuthContext, first_party_clients, get_auth, hash_api_key

router = APIRouter(include_in_schema=False)

SCOPE = "mcp"
GOSS_SCOPE = "goss"
GOSS_SOCIAL_SCOPE = "goss_social"
CHORUS_SCOPE = "chorus"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _issuer() -> str:
    return get_settings().public_api_url.rstrip("/")


def _resource() -> str:
    return f"{_issuer()}/mcp"


def _token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(32)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _pkce_ok(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


async def _body_params(request: Request) -> dict:
    """Token/revoke bodies, form-encoded (the spec) or JSON (some clients).

    Parsed here rather than through request.form() so the service keeps no
    multipart dependency for two endpoints that only ever carry flat fields.
    """
    raw = (await request.body()).decode("utf-8", "replace")
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("application/json"):
        try:
            data = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
        return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}
    return dict(parse_qsl(raw, keep_blank_values=True))


def _oauth_error(status: int, error: str, description: str) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"error": error, "error_description": description},
                        headers={"Cache-Control": "no-store"})



def _protected_resource_metadata() -> dict:
    return {
        "resource": _resource(),
        "authorization_servers": [_issuer()],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_documentation": f"{get_settings().public_web_url.rstrip('/')}/docs/quickstart-mcp",
    }


def _authorization_server_metadata() -> dict:
    issuer = _issuer()
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "registration_endpoint": f"{issuer}/oauth/register",
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "scopes_supported": [SCOPE, GOSS_SCOPE, GOSS_SOCIAL_SCOPE, CHORUS_SCOPE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
    }


_PUBLIC_DOC = {"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600"}


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_metadata():
    return JSONResponse(_protected_resource_metadata(), headers=_PUBLIC_DOC)


@router.get("/.well-known/oauth-protected-resource/mcp/directory")
def directory_protected_resource_metadata():
    metadata = _protected_resource_metadata()
    metadata["resource"] = f"{_issuer()}/mcp/directory"
    return JSONResponse(metadata, headers=_PUBLIC_DOC)


@router.get("/.well-known/oauth-protected-resource/mcp/claude")
def claude_protected_resource_metadata():
    metadata = _protected_resource_metadata()
    metadata["resource"] = f"{_issuer()}/mcp/claude"
    return JSONResponse(metadata, headers=_PUBLIC_DOC)


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/mcp")
@router.get("/.well-known/openid-configuration")
def authorization_server_metadata():
    return JSONResponse(_authorization_server_metadata(), headers=_PUBLIC_DOC)



class RegistrationRequest(BaseModel):
    redirect_uris: list[str] = []
    client_name: str | None = None
    grant_types: list[str] | None = None
    token_endpoint_auth_method: str | None = None
    response_types: list[str] | None = None
    scope: str | None = None


def _valid_redirect(uri: str) -> bool:
    try:
        u = urlparse(uri)
    except ValueError:
        return False
    if u.scheme == "https":
        return True
    if u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"):
        return True
    return bool(u.scheme) and u.scheme not in ("http",) and "." not in u.scheme


@router.post("/oauth/register")
def register_client(body: RegistrationRequest, db: Session = Depends(get_db)):
    uris = [u for u in (body.redirect_uris or []) if isinstance(u, str)]
    if not uris:
        return _oauth_error(400, "invalid_redirect_uri", "At least one redirect_uri is required.")
    if not all(_valid_redirect(u) for u in uris):
        return _oauth_error(400, "invalid_redirect_uri",
                            "redirect_uris must be https, http on loopback, or a custom app scheme.")
    scope = body.scope or SCOPE
    if scope not in (SCOPE, GOSS_SCOPE, GOSS_SOCIAL_SCOPE, CHORUS_SCOPE):
        return _oauth_error(400, "invalid_scope", "Supported scopes: mcp, goss, goss_social, chorus.")
    client = OAuthClient(client_name=(body.client_name or "MCP client")[:200], redirect_uris=uris, scope=scope)
    db.add(client)
    db.commit()
    return JSONResponse(status_code=201, headers={"Cache-Control": "no-store"}, content={
        "client_id": client.client_id,
        "client_id_issued_at": int(_aware(client.created_at).timestamp()),
        "redirect_uris": uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": client.scope,
        "client_name": client.client_name,
    })



@router.get("/oauth/authorize")
def authorize(request: Request, db: Session = Depends(get_db)):
    q = request.query_params
    client_id = q.get("client_id", "")
    redirect_uri = q.get("redirect_uri", "")
    client = db.query(OAuthClient).filter_by(client_id=client_id).first()

    if client is None:
        return _error_page("Unknown application", "This client_id is not registered.")
    if redirect_uri not in client.redirect_uris:
        return _error_page("Redirect mismatch",
                           "The redirect_uri does not match anything registered for this client.")

    state = q.get("state", "")
    if q.get("response_type") != "code":
        return _redirect_error(redirect_uri, state, "unsupported_response_type",
                               "Only response_type=code is supported.")
    challenge = q.get("code_challenge", "")
    if not challenge or q.get("code_challenge_method") != "S256":
        return _redirect_error(redirect_uri, state, "invalid_request",
                               "PKCE with code_challenge_method=S256 is required.")
    scope = q.get("scope") or client.scope
    if scope != client.scope:
        return _redirect_error(redirect_uri, state, "invalid_scope", "Scope must match the registered client.")
    if scope in (GOSS_SCOPE, GOSS_SOCIAL_SCOPE, CHORUS_SCOPE) and q.get("resource") != f"{_issuer()}/v1":
        return _redirect_error(redirect_uri, state, "invalid_target", "Goss requires the REST API resource.")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "scope": scope,
        "resource": q.get("resource") or _resource(),
    }
    workspace = q.get("workspace", "")
    if re.fullmatch(r"org_[0-9a-f]{32}", workspace):
        params["organization_id"] = workspace
    return _consent_page(client.client_name or "An application", params,
                         first_party=client_id in first_party_clients())


class ConsentBody(BaseModel):
    client_id: str
    redirect_uri: str
    code_challenge: str
    scope: str = SCOPE
    state: str = ""
    resource: str | None = None
    approved: bool = True
    use_case: str | None = None
    organization_id: str | None = None


@router.post("/oauth/consent")
def consent(body: ConsentBody, auth: AuthContext = Depends(get_auth),
            db: Session = Depends(get_db)):
    """Approve (or deny) an authorization, authenticated by a dashboard session.

    The browser first signs in through the normal /v1/auth flow to get an
    rg_sess_ token, then calls this with it. The code is bound to that
    session's organization, so a connector can only ever reach the org the
    signed-in user actually approved."""
    if auth.session is None:
        raise err("forbidden", "Approving a connection requires an email-verified dashboard session.")

    client = db.query(OAuthClient).filter_by(client_id=body.client_id).first()
    if client is None or body.redirect_uri not in client.redirect_uris:
        raise err("invalid_request", "Unknown client or redirect_uri.")

    if body.scope != client.scope:
        raise err("invalid_request", "Scope must match the registered client.")
    if body.scope in (GOSS_SCOPE, GOSS_SOCIAL_SCOPE, CHORUS_SCOPE) and body.resource != f"{_issuer()}/v1":
        raise err("invalid_request", "Goss requires the REST API resource.")
    if not body.code_challenge or len(body.code_challenge) != 43:
        raise err("invalid_request", "A valid S256 PKCE challenge is required.")

    if not body.approved:
        return {"redirect_to": _error_redirect(body.redirect_uri, body.state,
                                               "access_denied", "The user declined.")}

    org = auth.organization
    if body.organization_id and body.organization_id != org.id:
        member = team.membership(db, body.organization_id, auth.session.user_id)
        org = db.get(Organization, body.organization_id) if member else None
        if org is None:
            raise err("forbidden", "You are not a member of that workspace.")
    user = db.get(User, auth.session.user_id)
    if user is not None and not user.use_case and body.use_case in onboarding.QUESTIONS["use_case"]:
        user.use_case = body.use_case
    raw_code = _token("rgcode_")
    settings = get_settings()
    db.add(OAuthAuthorizationCode(
        code_hash=hash_api_key(raw_code), client_id=body.client_id,
        organization_id=org.id, user_id=auth.session.user_id,
        redirect_uri=body.redirect_uri, code_challenge=body.code_challenge,
        scope=body.scope or SCOPE, resource=body.resource,
        expires_at=_now() + timedelta(seconds=settings.oauth_authorization_code_ttl_seconds)))
    db.commit()
    args = {"code": raw_code}
    if body.state:
        args["state"] = body.state
    args["iss"] = _issuer()
    out = {"redirect_to": f"{body.redirect_uri}{'&' if '?' in body.redirect_uri else '?'}{urlencode(args)}"}
    if not first_run.has_run(db, org.id):
        out["first_job"] = first_run.job(user.use_case if user else None, user.email if user else None)
    return out



@router.post("/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    form = await _body_params(request)
    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        return _grant_authorization_code(form, db)
    if grant_type == "refresh_token":
        return _grant_refresh_token(form, db)
    return _oauth_error(400, "unsupported_grant_type",
                        "grant_type must be authorization_code or refresh_token.")


REFRESH_REUSE_GRACE = timedelta(seconds=60)


def _issue_tokens(db: Session, *, client_id: str, organization_id: str, user_id: str,
                  scope: str, resource: str | None, family_id: str) -> JSONResponse:
    settings = get_settings()
    access, refresh = _token("rg_oauth_"), _token("rg_refresh_")
    db.add(OAuthToken(
        access_token_hash=hash_api_key(access), refresh_token_hash=hash_api_key(refresh),
        client_id=client_id, organization_id=organization_id, user_id=user_id,
        scope=scope, resource=resource, family_id=family_id,
        expires_at=_now() + timedelta(seconds=settings.oauth_access_token_ttl_seconds),
        refresh_expires_at=_now() + timedelta(seconds=settings.oauth_refresh_token_ttl_seconds)))
    db.commit()
    return JSONResponse(headers={"Cache-Control": "no-store"}, content={
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": settings.oauth_access_token_ttl_seconds,
        "refresh_token": refresh,
        "scope": scope,
    })


def _grant_authorization_code(form: dict, db: Session) -> JSONResponse:
    code, verifier = form.get("code", ""), form.get("code_verifier", "")
    client_id, redirect_uri = form.get("client_id", ""), form.get("redirect_uri", "")
    if not code or not verifier:
        return _oauth_error(400, "invalid_request", "code and code_verifier are required.")
    rec = db.query(OAuthAuthorizationCode).filter_by(code_hash=hash_api_key(code)).first()
    if rec is None or rec.consumed_at is not None:
        return _oauth_error(400, "invalid_grant", "The authorization code is invalid or already used.")
    if _aware(rec.expires_at) < _now():
        return _oauth_error(400, "invalid_grant", "The authorization code has expired.")
    if rec.client_id != client_id or rec.redirect_uri != redirect_uri:
        return _oauth_error(400, "invalid_grant", "client_id or redirect_uri does not match the code.")
    if not _pkce_ok(verifier, rec.code_challenge):
        return _oauth_error(400, "invalid_grant", "PKCE verification failed.")
    claimed = (db.query(OAuthAuthorizationCode)
               .filter(OAuthAuthorizationCode.id == rec.id, OAuthAuthorizationCode.consumed_at.is_(None))
               .update({"consumed_at": _now()}, synchronize_session=False))
    db.commit()
    if claimed != 1:
        return _oauth_error(400, "invalid_grant", "The authorization code is invalid or already used.")
    return _issue_tokens(db, client_id=rec.client_id, organization_id=rec.organization_id,
                         user_id=rec.user_id, scope=rec.scope, resource=rec.resource,
                         family_id="fam_" + uuid.uuid4().hex)


def _grant_refresh_token(form: dict, db: Session) -> JSONResponse:
    raw, client_id = form.get("refresh_token", ""), form.get("client_id", "")
    if not raw:
        return _oauth_error(400, "invalid_request", "refresh_token is required.")
    rec = db.query(OAuthToken).filter_by(refresh_token_hash=hash_api_key(raw)).first()
    if rec is None:
        return _oauth_error(400, "invalid_grant", "The refresh token is invalid or was revoked.")
    if rec.revoked_at is not None:
        return _refresh_replayed(db, rec)
    if rec.refresh_expires_at and _aware(rec.refresh_expires_at) < _now():
        return _oauth_error(400, "invalid_grant", "The refresh token has expired. Reconnect the app.")
    if client_id and rec.client_id != client_id:
        return _oauth_error(400, "invalid_grant", "client_id does not match the refresh token.")
    rotated = (db.query(OAuthToken)
               .filter(OAuthToken.id == rec.id, OAuthToken.revoked_at.is_(None))
               .update({"revoked_at": _now()}, synchronize_session=False))
    db.commit()
    if rotated != 1:
        db.refresh(rec)
        return _refresh_replayed(db, rec)
    return _issue_tokens(db, client_id=rec.client_id, organization_id=rec.organization_id,
                         user_id=rec.user_id, scope=rec.scope, resource=rec.resource,
                         family_id=rec.family_id or rec.id)


def _refresh_replayed(db: Session, rec: OAuthToken) -> JSONResponse:
    """A refresh token presented again after rotation. Inside the grace
    window it is a duplicate of a request already answered: refuse it and
    leave the successor alone. Later, it is a second holder: revoke every
    token descended from the same grant so neither party keeps access, and
    the legitimate user reconnects through the browser."""
    revoked_at = _aware(rec.revoked_at) if rec.revoked_at else None
    if revoked_at is not None and _now() - revoked_at <= REFRESH_REUSE_GRACE:
        return _oauth_error(400, "invalid_grant", "The refresh token was already rotated; use the new one.")
    family = rec.family_id or rec.id
    (db.query(OAuthToken)
       .filter(OAuthToken.family_id == family, OAuthToken.revoked_at.is_(None))
       .update({"revoked_at": _now()}, synchronize_session=False))
    db.commit()
    return _oauth_error(400, "invalid_grant",
                        "This refresh token was reused after rotation. Every token from this "
                        "authorization has been revoked; reconnect the app.")



@router.post("/oauth/revoke")
async def revoke(request: Request, db: Session = Depends(get_db)):
    form = await _body_params(request)
    raw = form.get("token", "")
    if raw:
        h = hash_api_key(raw)
        rec = (db.query(OAuthToken).filter_by(access_token_hash=h).first()
               or db.query(OAuthToken).filter_by(refresh_token_hash=h).first())
        if rec is not None:
            family = rec.family_id or rec.id
            db.query(OAuthToken).filter(
                (OAuthToken.family_id == family) | (OAuthToken.id == rec.id)
            ).update({"revoked_at": _now()}, synchronize_session=False)
            db.commit()
    return JSONResponse({}, headers={"Cache-Control": "no-store"})



def _error_redirect(redirect_uri: str, state: str, error: str, description: str) -> str:
    args = {"error": error, "error_description": description}
    if state:
        args["state"] = state
    args["iss"] = _issuer()
    return f"{redirect_uri}{'&' if '?' in redirect_uri else '?'}{urlencode(args)}"


def _redirect_error(redirect_uri: str, state: str, error: str, description: str) -> RedirectResponse:
    return RedirectResponse(_error_redirect(redirect_uri, state, error, description), status_code=302)


def _page(title: str, inner: str, status: int = 200, aside: str = "", head: str = "") -> HTMLResponse:
    """The sign-in and connection pages, in the site's current look (the
    dashboard's sign-up: a white card, and on a wide screen the green pixel
    panel beside it). `aside` fills that panel; `head` replaces the brand line
    at the top of the card."""
    brand = head or ('<div class="brand"><img src="/static/favicon.svg" alt="" width="26" height="26"/>'
                     'RouterGrowth</div>')
    body = (f'<div class="shell split"><main class="card">{brand}{inner}</main>{aside}</div>' if aside
            else f'<div class="shell"><main class="card">{brand}{inner}</main></div>')
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="robots" content="noindex"/>
<title>{html.escape(title)} | RouterGrowth</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml"/>
<style>
@font-face{{font-family:'Inter';font-style:normal;font-weight:400 700;font-display:swap;src:url(https://fonts.gstatic.com/s/inter/v20/UcC73FwrK3iLTeHuS_nVMrMxCp50SjIa1ZL7W0Q5nw.woff2) format('woff2');unicode-range:U+0000-00FF,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,U+2000-206F,U+20AC,U+2122,U+2191,U+2193,U+2212,U+2215,U+FEFF,U+FFFD}}
:root{{--bg:#f7f8f7;--surface:#fff;--panel:#f1f3f1;--ink:#171a18;--muted:#6f746f;--muted2:#959a95;
--line:rgba(23,26,24,.10);--line2:rgba(23,26,24,.18);--accent:#0c7c59;--accent-soft:#e3f0ea;--green:#0f7f52;
--red:#bd382f;--sans:"Inter","Segoe UI",system-ui,sans-serif}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.55 var(--sans);-webkit-font-smoothing:antialiased;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:32px 20px}}
.shell{{width:100%;max-width:440px}}
.shell.split{{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,440px);gap:40px;align-items:stretch;max-width:1020px}}
.split .card{{grid-column:2;grid-row:1}}.split .side{{grid-column:1;grid-row:1}}
.card{{background:var(--surface);border:1px solid var(--line);border-radius:20px;padding:34px}}
.brand{{display:flex;align-items:center;gap:10px;font-weight:600;font-size:15px;margin-bottom:26px}}
.brand img{{border-radius:6px;image-rendering:pixelated}}
h1{{font-size:27px;font-weight:600;letter-spacing:-.035em;line-height:1.2;margin:0 0 10px}}
p{{margin:0}}
.lead{{font-size:14px;line-height:1.6;color:var(--muted);margin:0 0 24px}}
.lead b{{color:var(--ink);font-weight:600}}
label,.label{{display:block;font-size:13px;font-weight:500;color:var(--ink);margin:18px 0 8px}}
input,select,textarea{{width:100%;min-height:48px;padding:12px 14px;border:1px solid var(--line2);border-radius:10px;
font:inherit;font-size:16px;background:var(--surface);color:var(--ink)}}
input:focus,select:focus,textarea:focus{{outline:0;border-color:var(--accent);box-shadow:0 0 0 3px rgba(12,124,89,.15)}}
button{{font:inherit;cursor:pointer}}button:disabled{{opacity:.6;cursor:wait}}
.primary,.approve{{display:flex;align-items:center;justify-content:center;width:100%;min-height:48px;margin-top:18px;
border:0;border-radius:10px;background:var(--accent);color:#fff;font-size:14.5px;font-weight:600}}
.primary:hover,.approve:hover{{background:#0a6c4e}}
.deny{{display:flex;align-items:center;justify-content:center;min-height:48px;border:1px solid var(--line2);border-radius:10px;
background:var(--surface);color:var(--ink);font-size:14.5px;font-weight:600}}
.deny:hover{{background:var(--panel)}}
.row{{display:grid;grid-template-columns:1fr 1.5fr;gap:10px;margin-top:22px}}.row .approve{{margin-top:0}}
.row .hide+.approve,.row:has(>.approve.hide) .deny{{grid-column:1/-1}}
.social{{display:flex;align-items:center;justify-content:center;gap:12px;width:100%;min-height:48px;margin-bottom:10px;
border:1px solid var(--line2);background:var(--surface);color:var(--ink);font-size:14px;font-weight:500;border-radius:10px}}
.social:hover{{background:var(--panel)}}
.divider{{display:flex;align-items:center;gap:14px;color:var(--muted);font-size:12px;margin:22px 0 2px}}
.divider:before,.divider:after{{content:"";height:1px;background:var(--line);flex:1}}
.link{{background:none;border:0;padding:0;color:var(--green);font-weight:500;font-size:inherit}}
.link:hover{{text-decoration:underline}}
.pwlabel{{display:flex;justify-content:space-between;align-items:baseline;gap:10px}}.pwlabel .link{{font-size:12.5px}}
.muted-note{{font-size:12.5px;line-height:1.65;color:var(--muted);margin-top:14px}}
.err{{color:var(--red);font-size:13px;margin-top:12px}}.note-ok{{color:var(--muted);font-size:13px;margin-top:12px}}
.err:empty,.note-ok:empty{{display:none}}
.hide{{display:none!important}}
a{{color:var(--green)}}
.foot{{font-size:12px;line-height:1.7;color:var(--muted);text-align:center;border-top:1px solid var(--line);margin-top:26px;padding-top:18px}}
.foot a{{color:var(--muted);text-underline-offset:2px}}
.pair{{display:flex;align-items:center;gap:10px;margin-bottom:24px}}
.tile{{display:grid;place-items:center;flex:none;width:44px;height:44px;border-radius:12px;background:var(--panel);
border:1px solid var(--line);overflow:hidden;font-weight:600;font-size:18px;color:var(--ink)}}
.tile img{{width:28px;height:28px;object-fit:contain}}
.tile.rg{{background:#06241a;border-color:#06241a}}.tile.rg img{{width:44px;height:44px;image-rendering:pixelated}}
.dots{{flex:none;width:34px;height:2px;background:repeating-linear-gradient(90deg,var(--accent) 0 4px,transparent 4px 8px)}}
.ws{{display:flex;align-items:center;gap:12px;padding:12px 14px;border:1px solid var(--line);border-radius:12px;background:var(--panel)}}
.ws .mark{{width:8px;height:8px;background:var(--accent);flex:none}}
.ws span{{font-size:12.5px;color:var(--muted)}}.ws b{{font-weight:600;margin-left:auto;text-align:right}}
.can{{list-style:none;margin:0;padding:0;display:grid;gap:10px}}
.can li{{display:flex;gap:10px;font-size:14px;line-height:1.5}}
.can li:before{{content:"";flex:none;width:18px;height:18px;margin-top:1px;border-radius:5px;background:var(--accent-soft) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 6.2 5 8.6l4.6-5' fill='none' stroke='%230f7f52' stroke-width='1.7' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") center/12px no-repeat}}
.can li.no{{color:var(--muted)}}
.can li.no:before{{background:var(--panel) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M3.5 3.5l5 5m0-5-5 5' fill='none' stroke='%236f746f' stroke-width='1.6' stroke-linecap='round'/%3E%3C/svg%3E") center/12px no-repeat}}
.small{{font-size:12.5px;line-height:1.6;color:var(--muted);margin-top:12px}}
.safe{{display:flex;gap:10px;margin-top:20px;padding:12px 14px;border-radius:12px;background:var(--panel);font-size:12.5px;line-height:1.6;color:var(--muted)}}
.safe svg{{flex:none;margin-top:2px}}.safe b{{color:var(--ink);font-weight:600}}
.opt{{font-weight:400;color:var(--muted2);margin-left:4px}}
.chips{{display:flex;flex-wrap:wrap;gap:6px}}
.chip{{border:1px solid var(--line2);background:var(--surface);border-radius:999px;padding:6px 11px;font-size:12.5px;color:var(--ink)}}
.chip:hover{{border-color:var(--muted2)}}
.chip[aria-pressed=true]{{border-color:var(--accent);background:var(--accent-soft);color:var(--green)}}
.box{{padding:16px;border:1px solid var(--line);border-radius:12px;background:var(--panel)}}
.box b{{font-weight:600}}.box p{{font-size:13.5px;line-height:1.6;color:var(--muted);margin-top:8px}}.box p b{{color:var(--ink)}}
.box input,.box textarea{{background:var(--surface)}}
.jobtext{{min-height:150px;margin-top:12px;font-size:13.5px;line-height:1.55;resize:vertical}}
.side{{position:relative;display:flex;flex-direction:column;justify-content:center;gap:14px;padding:36px;background:var(--accent);
border-radius:28px;box-shadow:0 0 0 10px rgba(12,124,89,.13)}}
.side canvas{{position:absolute;inset:0;width:100%;height:100%;border-radius:inherit;pointer-events:none}}
.side figure{{position:relative;margin:0;background:#fff;border-radius:16px;padding:28px 30px;
box-shadow:0 1px 2px rgba(4,30,21,.2),0 18px 44px -10px rgba(4,30,21,.45)}}
.side .big{{font-size:25px;line-height:1.22;letter-spacing:-.03em;font-weight:500;text-wrap:pretty}}
.side .big em{{font-style:normal;color:var(--accent)}}
.side .sub{{margin-top:16px;font-size:14px;line-height:1.55;color:var(--muted)}}
.side blockquote{{margin:0;font-size:17px;line-height:1.45;letter-spacing:-.01em;color:var(--ink)}}
.side figcaption{{margin-top:14px;font-size:13px;line-height:1.5;color:var(--muted)}}.side figcaption b{{display:block;color:var(--ink);font-weight:600}}
.qpill{{display:inline-flex;align-items:center;gap:8px;min-height:30px;margin-bottom:16px;padding:0 12px;border:1px solid var(--line2);
border-radius:999px;font-size:12.5px;color:var(--muted);text-decoration:none}}
.qpill i{{width:7px;height:7px;background:var(--accent)}}.qpill b{{color:var(--ink);font-weight:600}}
@media(max-width:900px){{.shell.split{{grid-template-columns:1fr;max-width:440px}}.split .card{{grid-column:1}}.side{{display:none}}}}
@media(max-width:600px){{body{{padding:16px 12px;align-items:flex-start}}.card{{padding:26px 22px}}h1{{font-size:25px}}}}
</style></head><body>{body}</body></html>"""
    return HTMLResponse(doc, status_code=status, headers={"Cache-Control": "no-store"})


def _error_page(title: str, detail: str) -> HTMLResponse:
    return _page(title, f"<h1>{html.escape(title)}</h1><p class='lead'>{html.escape(detail)}</p>"
                        f"<p class='muted-note'>If you were connecting an app, start the connection again. "
                        f"Questions: <a href='mailto:hello@routergrowth.com'>hello@routergrowth.com</a>.</p>",
                 status=400)


def _redirect_label(redirect_uri: str) -> str:
    """What to show the user for the registered redirect: the host for web
    callbacks, the scheme for installed apps."""
    try:
        u = urlparse(redirect_uri)
    except ValueError:
        return redirect_uri
    if u.scheme in ("http", "https"):
        return u.hostname or redirect_uri
    return f"{u.scheme}:// (an app on this device)"


_CLIENT_MARKS = (
    ("claude code", "/static/agents/claude-code.png", ()),
    ("claude", "/static/agents/claude-code.png", ("claude.ai", "claude.com")),
    ("chatgpt", "/static/platforms/openai.svg", ("chatgpt.com", "chat.openai.com")),
    ("openai", "/static/platforms/openai.svg", ("chatgpt.com", "chat.openai.com")),
    ("codex", "/static/agents/codex.png", ()),
    ("cursor", "/static/agents/cursor.png", ()),
    ("gemini", "/static/agents/gemini-cli.png", ()),
    ("hermes", "/static/agents/hermes.png", ()),
    ("cline", "/static/agents/cline.png", ()),
    ("copilot", "/static/agents/copilot.png", ()),
    ("openclaw", "/static/agents/openclaw.png", ()),
)


def _client_mark(client_name: str, redirect_uri: str) -> str:
    """The tile for the app being connected: its mark when its callback
    vouches for the name, else its first letter."""
    lowered = client_name.lower()
    try:
        u = urlparse(redirect_uri)
    except ValueError:
        u = None
    host = (u.hostname or "") if u else ""
    scheme = (u.scheme or "") if u else ""
    local = host in ("127.0.0.1", "localhost", "::1")
    for key, src, hosts in _CLIENT_MARKS:
        if key not in lowered:
            continue
        own_site = any(host == h or host.endswith(f".{h}") for h in hosts)
        own_scheme = scheme not in ("http", "https", "") and key.split()[0] in scheme
        if local or own_site or own_scheme:
            return f'<span class="tile"><img src="{src}" alt=""/></span>'
        break
    initial = html.escape((client_name.strip()[:1] or "A").upper())
    return f'<span class="tile" aria-hidden="true">{initial}</span>'


def _permissions(scope: str | None) -> tuple[list[str], list[str]]:
    if scope == GOSS_SCOPE:
        return ([
            "Read your RouterGrowth account identity, wallet, and individual data runs",
            "Scrape websites and search public X posts",
            "Each data request is capped at $0.025. Goss limits scans to $0.10 and three per account per day.",
            "Goss covers Jev analysis.",
        ], ["Create keys, change billing, or run other capabilities"])
    if scope == GOSS_SOCIAL_SCOPE:
        return ([
            "Read your RouterGrowth account identity, wallet, and individual runs",
            "Scrape websites and search public posts on X, Reddit, Facebook and Hacker News",
            "Each data request is capped at $0.08. Goss limits scans to $0.50 and three per account per day.",
            "Goss covers Jev analysis.",
        ], ["Create keys, change billing, post messages, or run other capabilities"])
    if scope == CHORUS_SCOPE:
        return ([
            "Read your account identity, wallet and individual data runs",
            "Inspect data prices and scrape public websites",
            "Discover creators and track public posts on TikTok, Instagram, YouTube and X",
            "Each data request is capped at $0.15. FindUGC applies your workspace daily budget.",
        ], ["Send messages, create keys or change billing"])
    return ([
        "Find and run GTM data calls: leads, work emails, SEO, social and ads",
        "See its runs and your wallet balance",
        "Spend from your prepaid balance, every call priced before it runs",
    ], [])


_LOCK = ('<svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true"><rect x="3" y="7" width="10" height="7" rx="1.5" '
         'fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" fill="none" '
         'stroke="currentColor" stroke-width="1.4"/></svg>')

_SIDE_PX = """<script>(function(){
  var cv = document.getElementById('side-px'), panel = cv && cv.parentNode;
  if (!cv || !cv.getContext) return;
  var still = matchMedia('(prefers-reduced-motion: reduce)').matches, dpr = Math.min(window.devicePixelRatio || 1, 2);
  var cells = [], w = 0, h = 0, raf = 0, last = 0;
  function rnd(x, y, s){ var n = Math.imul(x + 7919 * s, 374761393) ^ Math.imul(y + 104729 * s, 668265263);
    n = Math.imul(n ^ (n >>> 13), 1274126177); return ((n ^ (n >>> 16)) >>> 0) / 4294967296; }
  function build(){
    w = panel.clientWidth; h = panel.clientHeight; cells = [];
    cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
    if (!w || !h) return;
    var cols = Math.max(1, Math.round(w / 20)), rows = Math.max(1, Math.round(h / 20)), px = w / cols, py = h / rows;
    for (var y = 0; y < rows; y++) for (var x = 0; x < cols; x++)
      cells.push({x: Math.round(x * px + (px - 8) / 2), y: Math.round(y * py + (py - 8) / 2), r: rnd(x, y, 6), s: rnd(x, y, 7)});
    draw(performance.now()); go();
  }
  function draw(now){
    var c = cv.getContext('2d');
    c.setTransform(dpr, 0, 0, dpr, 0, 0); c.clearRect(0, 0, w, h);
    c.lineWidth = 1; c.strokeStyle = '#fff'; c.fillStyle = '#b8f5dc';
    for (var i = 0; i < cells.length; i++) {
      var p = cells[i];
      c.globalAlpha = .26; c.strokeRect(p.x + .5, p.y + .5, 7, 7);
      var z = still ? 9 : ((p.x + p.y) / (w + h) - ((now / 4000) % 1) * 1.3 + .15) / .06, band = Math.exp(-z * z) * (.45 + .55 * p.s);
      if (p.r > .34 && band < .08) continue;
      var v = still ? (p.s > .5 ? .7 : .2) : p.r > .34 ? 0 : Math.pow(Math.max(0, Math.sin(now / (500 + 1100 * p.s) + p.s * 40)), 2);
      c.globalAlpha = Math.min(1, .12 + .8 * Math.max(v, band)); c.fillRect(p.x, p.y, 8, 8);
    }
    c.globalAlpha = 1;
  }
  function frame(now){ raf = 0; if (!w || document.hidden) return; if (now - last > 55) { last = now; draw(now); } raf = requestAnimationFrame(frame); }
  function go(){ if (!still && !raf && w) raf = requestAnimationFrame(frame); }
  if ('ResizeObserver' in window) new ResizeObserver(build).observe(panel); else { build(); addEventListener('resize', build); }
  document.addEventListener('visibilitychange', go);
})();</script>"""


def _side_panel(name: str) -> str:
    return f"""<aside class="side" aria-label="What connecting {name} does">
  <canvas id="side-px" aria-hidden="true"></canvas>
  <figure>
    <p class="big">{name} gets <em>your GTM data and tools</em>: leads, work emails, SEO, social and ads.</p>
    <p class="sub">Ask in {name}. It picks the right data call, and every call is priced before it runs and paid from one balance.</p>
  </figure>
  <figure>
    <a class="qpill" href="https://www.g2.com/products/routergrowth/reviews" target="_blank" rel="noopener"><i aria-hidden="true"></i><b>Customer reviews</b>on G2</a>
    <blockquote>&ldquo;Setup was extremely easy: it connected to GPT in minutes.&rdquo;</blockquote>
    <figcaption><b>Chris H.</b>Associate Software Engineer</figcaption>
  </figure>
  {_SIDE_PX}
</aside>"""


def _consent_page(client_name: str, params: dict, first_party: bool = False) -> HTMLResponse:
    cfg = (json.dumps(params).replace("<", "\\u003c")
           .replace(">", "\\u003e").replace("&", "\\u0026"))
    origins = json.dumps({"api": _issuer(), "web": get_settings().public_web_url.rstrip("/")}).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    app_json = json.dumps(client_name).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    name = html.escape(client_name)
    web = html.escape(get_settings().public_web_url.rstrip("/"))
    back_to = html.escape(_redirect_label(params.get("redirect_uri", "")))
    loopback = urlparse(params.get("redirect_uri", "")).hostname in ("127.0.0.1", "localhost", "::1")
    remote_hint = (f" If {name} runs on a server instead, the next screen gives you a link to paste into it."
                   if loopback else "")
    code_ttl_ms = get_settings().oauth_authorization_code_ttl_seconds * 1000
    can, cannot = _permissions(params.get("scope"))
    allowed = ("".join(f"<li>{html.escape(item)}</li>" for item in can)
               + "".join(f'<li class="no">Cannot {html.escape(item[0].lower() + item[1:])}</li>' for item in cannot))
    dest = f"<b>{back_to}</b>" + (", an app on this computer" if loopback else "")
    heading = "Sign in to RouterGrowth" if first_party else f"Connect {name}"
    intro = (f"Use your RouterGrowth account to open <b>{name}</b>."
             if first_party else
             f"Sign in to RouterGrowth to let <b>{name}</b> run data calls for you, paid from your workspace balance.")
    use_case_chips = "".join(f'<button class="chip" type="button" data-usecase="{k}" aria-pressed="false">'
                             f'{html.escape(label)}</button>' for k, label in onboarding.USE_CASES)
    head = ("" if first_party else
            f'<div class="pair">{_client_mark(client_name, params.get("redirect_uri", ""))}'
            '<span class="dots" aria-hidden="true"></span>'
            '<span class="tile rg"><img src="/static/favicon.svg" alt=""/></span></div>')
    aside = "" if first_party else _side_panel(name)
    inner = f"""
<h1>{heading}</h1>
<p class="lead" id="intro">{intro}</p>

<div id="signin">
  <div id="social" class="hide">
    <button class="social" id="social-google" type="button"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="#4285F4" d="M21.6 12.23c0-.71-.06-1.39-.18-2.05H12v3.88h5.38a4.6 4.6 0 0 1-2 3.02v2.51h3.24c1.9-1.75 2.98-4.32 2.98-7.36z"/><path fill="#34A853" d="M12 22c2.7 0 4.96-.9 6.62-2.41l-3.24-2.51c-.9.6-2.05.96-3.38.96-2.61 0-4.83-1.76-5.62-4.12H3.04v2.59A10 10 0 0 0 12 22z"/><path fill="#FBBC05" d="M6.38 13.92a6 6 0 0 1 0-3.84V7.49H3.04a10 10 0 0 0 0 9.02z"/><path fill="#EA4335" d="M12 5.96c1.47 0 2.79.51 3.82 1.51l2.87-2.87A9.62 9.62 0 0 0 12 2a10 10 0 0 0-8.96 5.49l3.34 2.59C7.17 7.72 9.39 5.96 12 5.96z"/></svg>Continue with Google</button>
    <button class="social" id="social-github" type="button"><svg viewBox="0 0 24 24" width="19" height="19" fill="currentColor" aria-hidden="true"><path d="M12 .75a11.25 11.25 0 0 0-3.56 21.92c.56.1.77-.24.77-.54v-2.1c-3.13.68-3.79-1.33-3.79-1.33-.51-1.3-1.25-1.65-1.25-1.65-1.02-.7.08-.68.08-.68 1.13.08 1.72 1.16 1.72 1.16 1 1.72 2.64 1.22 3.28.93.1-.73.39-1.22.71-1.5-2.5-.29-5.13-1.25-5.13-5.57 0-1.23.44-2.23 1.16-3.02-.12-.28-.5-1.43.11-2.98 0 0 .95-.3 3.1 1.15a10.8 10.8 0 0 1 5.62 0c2.15-1.45 3.1-1.15 3.1-1.15.61 1.55.23 2.7.11 2.98.72.79 1.16 1.79 1.16 3.02 0 4.33-2.64 5.28-5.15 5.56.4.35.76 1.03.76 2.08v3.1c0 .3.2.65.78.54A11.25 11.25 0 0 0 12 .75z"/></svg>Continue with GitHub</button>
    <div class="divider"><span>or use your email</span></div>
  </div>
  <label for="email">Email address</label>
  <input id="email" type="email" autocomplete="email" autocapitalize="none" spellcheck="false" placeholder="you@company.com"/>
  <div id="step-password">
    <div class="pwlabel"><label for="password">Password</label><button class="link" id="use-code" type="button">Email me a code instead</button></div>
    <input id="password" type="password" autocomplete="current-password" placeholder="Enter your password" maxlength="200"/>
    <button class="primary" id="signin-password" type="button">Sign in</button>
    <p class="muted-note">New here? <button class="link" id="create-account" type="button">Create an account</button> with this email and password.</p>
    <p class="muted-note"><a href="{web}/dashboard#forgot" target="_blank" rel="noopener">Forgot your password?</a></p>
  </div>
  <div id="step-email" class="hide">
    <button class="primary" id="send" type="button">Email me a sign-in code</button>
    <p class="muted-note">We send a 6-digit code. New here? You name your workspace next. <button class="link" id="use-password" type="button">Use my password instead</button></p>
  </div>
  <div id="step-code" class="hide">
    <label for="code">6-digit code</label>
    <input id="code" inputmode="numeric" autocomplete="one-time-code" placeholder="123456"/>
    <div id="org-wrap" class="hide">
      <label for="org">Workspace name</label>
      <input id="org" type="text" placeholder="Acme"/>
    </div>
    <button class="primary" id="verify" type="button">Continue</button>
  </div>
  <div class="note-ok" id="note"></div>
  <div class="err" id="err"></div>
</div>

<div id="consent" class="hide">
  <div id="first-party-grant">
    <div class="ws"><span class="mark" aria-hidden="true"></span><span>Workspace</span><b id="orgname"></b></div>
    <div id="orgpick-wrap" class="hide">
      <label for="orgpick">Workspace to connect</label>
      <select id="orgpick"></select>
    </div>
    <p class="label">{name} will be able to</p>
    <ul class="can">{allowed}</ul>
    <p class="small">You can disconnect it at any time, which stops its access immediately.</p>
    <div class="safe">{_LOCK}<span>After you authorize, your browser is sent to {dest}. Any app can register under any name: if that is not {name}, deny.{remote_hint}</span></div>
  </div>
  <div id="usecase-wrap" class="hide">
    <label>What do you want to do first? <span class="opt">Optional</span></label>
    <div class="chips" id="usecase">{use_case_chips}</div>
  </div>
  <div class="row">
    <button class="deny" id="deny">Deny</button>
    <button class="approve" id="approve">Authorize</button>
  </div>
  <p class="muted-note"><button class="link" id="switch-account">Use another account</button></p>
  <div class="err" id="err2"></div>
</div>

<div id="done" class="hide">
  <div class="box">
    <b id="done-title">Authorized</b>
    <p id="done-lead">Sending you back to <b>{name}</b> on this computer…</p>
    <p id="done-help">If your browser then says <b>This site can't be reached</b>, {name} runs on another machine. Come back to this page, or copy the link below, and paste it into {name} within 5 minutes.</p>
    <label for="cb-url">Link for {name}</label>
    <input id="cb-url" readonly spellcheck="false"/>
  </div>
  <div class="row">
    <button class="deny" id="cb-copy" type="button">Copy link</button>
    <button class="approve" id="cb-go" type="button">Continue now</button>
  </div>
  <div class="note-ok" id="cb-note"></div>
</div>

<div id="next" class="hide">
  <div class="box">
    <b>Authorized. Now give {name} its first job</b>
    <p>Back in {name}, open a new chat and send this. It runs on your free credit and costs a few cents.</p>
    <textarea id="job-text" class="jobtext" readonly aria-label="First job for {name}"></textarea>
  </div>
  <button class="primary" id="job-go" type="button">Copy it and continue to {name}</button>
  <p class="muted-note" style="text-align:center"><button class="link" id="job-skip" type="button">Continue without copying</button></p>
</div>

<p class="foot">Authorizing shares this RouterGrowth workspace only. <a href="{web}/docs/quickstart-mcp" target="_blank" rel="noopener">How connections work</a></p>

<script type="application/json" id="cfgdata">{cfg}</script>
<script type="application/json" id="origins">{origins}</script>
<script type="application/json" id="appname">{app_json}</script>
<script type="application/json" id="firstparty">{"true" if first_party else "false"}</script>
<script>
const CFG = JSON.parse(document.getElementById('cfgdata').textContent);
const ORIGINS = JSON.parse(document.getElementById('origins').textContent);
const APP = (() => {{ try {{ return JSON.parse(document.getElementById('appname').textContent) || 'the app'; }}
                      catch (e) {{ return 'the app'; }} }})();
const CODE_TTL_MS = {code_ttl_ms};
const FIRST_PARTY = JSON.parse(document.getElementById('firstparty').textContent) === true;
const CB_STORE = 'rg_oauth_cb:' + CFG.state;
const API = ORIGINS.api;
const KEY_STORE = 'rg_dashboard_key';
const SOCIAL_STORE = 'rg_social_verifier';
let session = null;
const $ = id => document.getElementById(id);
function show(id, on){{ $(id).classList.toggle('hide', !on); }}
function fail(msg){{ $('note').textContent = ''; $('err').textContent = msg; }}
function note(msg){{ $('err').textContent = ''; $('note').textContent = msg; }}
async function post(path, body, token){{
  const h = {{'Content-Type':'application/json'}};
  if (token) h['Authorization'] = 'Bearer ' + token;
  const r = await fetch(API + path, {{method:'POST', headers:h, body:JSON.stringify(body)}});
  const data = await r.json().catch(()=>({{}}));
  return {{ok:r.ok, data}};
}}
function errmsg(data, fallback){{ return (data && data.error && data.error.message) || fallback; }}
// A referral code the site kept for this browser (/dashboard?ref=...): it goes with a new account,
// whichever way the account is made here.
function refCode(){{ try {{ return localStorage.getItem('rg_ref_code') || null; }} catch (e) {{ return null; }} }}
// Loopback redirects: keep the callback link on this page (and in this tab's
// sessionStorage, for the Back button) so an agent on a server can be finished
// by pasting it. Nothing here can tell whether the app is listening.
let doneUrl = null;
function isLoopback(url){{
  try {{ return ['127.0.0.1', 'localhost', '[::1]'].indexOf(new URL(url).hostname) >= 0; }} catch (e) {{ return false; }}
}}
function savedCallback(){{
  try {{ const s = JSON.parse(sessionStorage.getItem(CB_STORE) || 'null'); return s && s.url ? s : null; }}
  catch (e) {{ return null; }}
}}
function showDone(url, at, returning){{
  doneUrl = url;
  show('signin', false); show('consent', false); show('intro', false); show('done', true);
  $('cb-url').value = url;
  if (!returning) return;
  const left = at + CODE_TTL_MS - Date.now();
  show('cb-go', false);
  if (left <= 0) {{
    $('done-title').textContent = 'This link has expired';
    $('done-lead').textContent = 'If ' + APP + ' is not connected yet, start the connection again from ' + APP + '.';
    $('done-help').textContent = '';
    $('cb-url').value = ''; show('cb-copy', false);
    try {{ sessionStorage.removeItem(CB_STORE); }} catch (e) {{}}
    return;
  }}
  const until = new Date(at + CODE_TTL_MS).toLocaleTimeString([], {{hour: '2-digit', minute: '2-digit'}});
  $('done-title').textContent = 'Finish in ' + APP;
  $('done-lead').textContent = 'If ' + APP + ' already says it is connected, you are done. If your browser could not reach it, '
    + 'which is normal when it runs on a server, copy this link and paste it into ' + APP + '.';
  $('done-help').textContent = 'The link works until ' + until + '.';
}}
$('cb-copy').onclick = async () => {{
  const input = $('cb-url');
  try {{ await navigator.clipboard.writeText(input.value); }}
  catch (e) {{ input.select(); document.execCommand('copy'); }}
  $('cb-note').textContent = 'Copied. Paste it into ' + APP + '.';
}};
$('cb-go').onclick = () => {{ if (doneUrl) location.href = doneUrl; }};
if (globalThis.addEventListener) globalThis.addEventListener('pageshow', e => {{
  // Back from the browser's "can't be reached" page, restored from the bfcache
  const s = savedCallback();
  if (e.persisted && s) showDone(s.url, s.at, true);
}});
// RouterGrowth's own app, with a login already saved: the page is only passed through, so it
// shows one plain line and no heading. The heading comes back when there is something to do.
function passing(on){{
  if (!FIRST_PARTY) return;
  const h1 = document.querySelector('h1');
  if (h1) h1.classList.toggle('hide', on);
  show('intro', !on);
}}
function signedIn(data){{
  session = data.session_token;
  try {{ localStorage.setItem(KEY_STORE, session); }} catch (e) {{}}
  try {{ localStorage.removeItem('rg_ref_code'); }} catch (e) {{}}  // the referral code went with the account
  $('orgname').textContent = data.organization.name;
  if (FIRST_PARTY) {{ firstPartyContinue(); return; }}
  $('intro').textContent = 'Check the workspace and what ' + APP + ' can do, then authorize.';
  show('signin', false); show('consent', true);
  fetch(API + '/v1/auth/whoami', {{headers: {{Authorization: 'Bearer ' + session}}, cache: 'no-store'}})
    .then(r => r.ok ? r.json() : null).then(me => {{ if (me && me.session) askUseCase(!me.session.profile); }})
    .catch(() => {{}});
  pickWorkspace();
}}
// Someone in several workspaces (app/team.py) picks which one the app reaches:
// consent binds the code to CFG.organization_id, the session's workspace by default.
function pickWorkspace(){{
  fetch(API + '/v1/workspaces', {{headers: {{Authorization: 'Bearer ' + session}}, cache: 'no-store'}})
    .then(r => r.ok ? r.json() : null).then(w => {{
      if (!w || !w.items || w.items.length < 2) return;
      const sel = $('orgpick');
      sel.textContent = '';
      w.items.forEach(o => {{
        const opt = document.createElement('option');
        opt.value = o.id; opt.textContent = o.name + ' (' + o.role + ')';
        opt.selected = CFG.organization_id ? o.id === CFG.organization_id : o.current;
        sel.appendChild(opt);
      }});
      show('orgpick-wrap', true);
      const named = () => {{ const o = w.items.find(i => i.id === sel.value); if (o) $('orgname').textContent = o.name; }};
      named();
      sel.onchange = () => {{ CFG.organization_id = sel.value; named(); }};
    }}).catch(() => {{}});
}}
// RouterGrowth's own app: approve at once, unless a new account still has to
// say what it wants to do first (that answer picks its first job).
async function firstPartyContinue(){{
  show('signin', false); passing(true); note('Opening your workspace…');
  let me = null;
  try {{
    const r = await fetch(API + '/v1/auth/whoami', {{headers: {{Authorization: 'Bearer ' + session}}, cache: 'no-store'}});
    me = r.ok ? await r.json() : null;
  }} catch (e) {{}}
  // A workspace switch from inside the app (CFG.organization_id) is someone already using it: no question.
  // Someone whose onboarding happens in the app (whoami says so) is asked there.
  if (me && me.session && !me.session.profile && !me.session.app_onboarding && !CFG.organization_id) {{
    note(''); passing(false);
    $('intro').textContent = 'One question before we open ' + APP + '.';
    show('first-party-grant', false); show('deny', false); show('switch-account', false);
    $('approve').textContent = 'Continue';
    show('consent', true); askUseCase(true);
    return;
  }}
  decide(true);
}}
function mode(m){{
  show('step-password', m === 'password'); show('step-email', m === 'code'); show('step-code', false);
  $('err').textContent = ''; $('note').textContent = '';
  (m === 'password' ? $('password') : $('email')).focus();
}}
$('use-code').onclick = () => mode('code');
$('use-password').onclick = () => mode('password');

// Password: same endpoint as the dashboard sign-in.
$('signin-password').onclick = async () => {{
  const email = $('email').value.trim(), password = $('password').value;
  if (!email || !password) {{ fail('Enter your email and password.'); return; }}
  $('signin-password').disabled = true;
  const {{ok, data}} = await post('/v1/auth/sign-in', {{email, password}});
  $('signin-password').disabled = false;
  if (!ok) {{ fail(errmsg(data, 'Email or password is incorrect.')); return; }}
  signedIn(data);
}};
$('password').addEventListener('keydown', e => {{ if (e.key === 'Enter') $('signin-password').click(); }});

// New account: created and signed in at once, no email step.
$('create-account').onclick = async () => {{
  const email = $('email').value.trim(), password = $('password').value;
  if (!email || password.length < 8) {{ fail('Enter your email and a password of at least 8 characters.'); return; }}
  $('create-account').disabled = true;
  // The first touch the site stored for this browser (app/attribution.py); absent off the www origin.
  let first_touch = null;
  try {{ first_touch = JSON.parse(localStorage.getItem('rg_first_touch')); }} catch (e) {{}}
  try {{ if (navigator.globalPrivacyControl || localStorage.getItem('rg_x_pixel') === 'no') {{ first_touch = first_touch || {{}}; first_touch.x_refused = '1'; }} }} catch (e) {{}}
  const {{ok, data}} = await post('/v1/auth/password/signup', {{email, password, first_touch, referral_code: refCode()}});
  $('create-account').disabled = false;
  if (!ok) {{ fail(errmsg(data, 'Could not create your account.')); return; }}
  signedIn(data);
}};
$('email').addEventListener('keydown', e => {{
  if (e.key !== 'Enter') return;
  if (!$('step-password').classList.contains('hide')) $('password').focus(); else $('send').click();
}});

// Emailed code: works for every account and creates one on first sign-in.
$('send').onclick = async () => {{
  const email = $('email').value.trim();
  if (!email) {{ fail('Enter your email.'); return; }}
  $('send').disabled = true;
  const {{ok, data}} = await post('/v1/auth/request-code', {{email}});
  $('send').disabled = false;
  if (!ok) {{ fail(errmsg(data, 'Could not send a code.')); return; }}
  show('step-email', false); show('step-code', true); note('Check your inbox for the code.');
  if (data.dev_code) $('code').value = data.dev_code;
  $('code').focus();
}};
$('verify').onclick = async () => {{
  const email = $('email').value.trim(), code = $('code').value.trim();
  const body = {{email, code}};
  if (refCode()) body.referral_code = refCode();
  if (!$('org-wrap').classList.contains('hide')) body.organization_name = $('org').value.trim();
  $('verify').disabled = true;
  const {{ok, data}} = await post('/v1/auth/verify-code', body);
  $('verify').disabled = false;
  if (!ok) {{
    if (data.error && data.error.code === 'org_name_required') {{
      // First sign-in: the code stays valid; submit it again with a name.
      show('org-wrap', true); $('org').focus();
      note('New account: name your workspace, then continue.');
      return;
    }}
    fail(errmsg(data, 'That code did not work.')); return;
  }}
  signedIn(data);
}};
$('code').addEventListener('keydown', e => {{ if (e.key === 'Enter') $('verify').click(); }});

// Google / GitHub: the dashboard's social sign-in, told to come back here.
// The verifier stays in this tab; the provider redirect carries a one-use
// ticket that is useless without it.
function b64url(bytes){{ return btoa(String.fromCharCode.apply(null, bytes)).replace(/\\+/g, '-').replace(/\\//g, '_').replace(/=+$/, ''); }}
async function social(provider){{
  const btn = $('social-' + provider);
  btn.disabled = true;
  try {{
    const verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
    sessionStorage.setItem(SOCIAL_STORE, verifier);
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
    const q = new URLSearchParams({{handoff_challenge: b64url(new Uint8Array(digest)), return_to: location.pathname + location.search}});
    if (refCode()) q.set('referral_code', refCode());
    location.assign(API + '/v1/auth/social/' + provider + '/start?' + q);
  }} catch (e) {{
    btn.disabled = false;
    fail('Could not start sign-in. Allow browser storage, or use your email.');
  }}
}}
$('social-google').onclick = () => social('google');
$('social-github').onclick = () => social('github');
fetch(API + '/v1/auth/social/providers').then(r => r.json()).then(d => {{
  const enabled = (d && d.providers) || [];
  ['google', 'github'].forEach(p => show('social-' + p, enabled.indexOf(p) >= 0));
  show('social', enabled.length > 0);
}}).catch(() => {{}});
async function finishSocial(){{
  const params = new URLSearchParams(location.hash.slice(1));
  if (!params.has('social_ticket') && !params.has('social_error')) return;
  history.replaceState(null, '', location.pathname + location.search);
  if (params.has('social_error')) {{
    const messages = {{cancelled: 'Sign-in was cancelled. Try again or use your email.',
      unavailable: 'This sign-in option is not available. Use your email.',
      invalid_state: 'We could not verify this sign-in. Please start again.',
      expired: 'This sign-in expired. Please try again.',
      provider_failed: 'We could not verify your account. Try again, or use your email.'}};
    fail(messages[params.get('social_error')] || 'Sign-in did not complete. Please try again.');
    return;
  }}
  let verifier = null;
  try {{ verifier = sessionStorage.getItem(SOCIAL_STORE); sessionStorage.removeItem(SOCIAL_STORE); }} catch (e) {{}}
  if (!verifier) {{ fail('Please start sign-in again in this browser tab.'); return; }}
  note('Signing you in…');
  const {{ok, data}} = await post('/v1/auth/social/exchange', {{ticket: params.get('social_ticket'), verifier}});
  if (!ok) {{ fail(errmsg(data, 'Sign-in did not complete. Please try again.')); return; }}
  signedIn(data);
}}
async function restoreSession(){{
  // Validate only dashboard sessions. API keys and connector tokens cannot consent.
  let saved = null;
  try {{ saved = localStorage.getItem(KEY_STORE); }} catch (e) {{}}
  if (!saved || !saved.startsWith('rg_sess_')) return false;
  try {{
    const r = await fetch(API + '/v1/auth/whoami', {{headers: {{Authorization: 'Bearer ' + saved}}, cache: 'no-store', signal: AbortSignal.timeout(5000)}});
    const me = await r.json();
    if (!r.ok || me.auth_kind !== 'session' || !me.session || !me.organization) return false;
    signedIn({{session_token: saved, organization: me.organization}});
    return true;
  }} catch (e) {{ return false; }}
}}
async function startConsent(){{
  const cb = savedCallback();
  if (cb) {{ showDone(cb.url, cb.at, true); return; }}  // back from an unreachable loopback redirect
  show('signin', false);
  passing(true);
  note(FIRST_PARTY ? 'Opening your workspace…' : 'Checking your RouterGrowth login…');
  if (location.hash.includes('social_ticket=') || location.hash.includes('social_error=')) {{
    // Social login returns to the dashboard origin, where its verifier was stored.
    await finishSocial();
    if (!session) {{ passing(false); show('signin', true); }}
    return;
  }}
  if (await restoreSession()) {{ note(''); return; }}
  if (location.origin !== new URL(ORIGINS.web).origin) {{
    location.replace(ORIGINS.web + location.pathname + location.search);
    return;
  }}
  note(''); passing(false); show('signin', true);
}}
$('switch-account').onclick = () => {{
  if (location.origin !== new URL(ORIGINS.web).origin) {{
    location.replace(ORIGINS.web + location.pathname + location.search); return;
  }}
  session = null;
  show('consent', false); show('signin', true); note('');
}};
startConsent();

// A signup made on this page never saw the dashboard questions: ask the one
// that picks the first job. The dashboard asks the rest later.
let useCase = null;
function askUseCase(on){{ show('usecase-wrap', !!on); }}
$('usecase').onclick = e => {{
  const b = e.target.closest && e.target.closest('[data-usecase]');
  if (!b) return;
  useCase = b.dataset.usecase;
  $('usecase').querySelectorAll('[data-usecase]').forEach(x => x.setAttribute('aria-pressed', String(x === b)));
}};
// Web apps (claude.ai, ChatGPT) send the browser to their settings page, not to
// a chat: hand over the first job to paste before leaving.
function showNext(url, job){{
  doneUrl = url;
  show('signin', false); show('consent', false); show('intro', false); show('next', true);
  $('job-text').value = job.prompt;
  const go = () => {{ location.href = url; }};
  $('job-go').onclick = async () => {{
    try {{ await navigator.clipboard.writeText(job.prompt); }}
    catch (e) {{ $('job-text').select(); try {{ document.execCommand('copy'); }} catch (e2) {{}} }}
    go();
  }};
  $('job-skip').onclick = go;
  setTimeout(go, CODE_TTL_MS - 60000);  // the code expires; never strand the connection
}}
async function decide(approved){{
  $('err2').textContent = '';
  const body = Object.assign({{approved}}, CFG, useCase ? {{use_case: useCase}} : {{}});
  const {{ok, data}} = await post('/oauth/consent', body, session);
  if (ok && data.redirect_to && approved && data.first_job && !FIRST_PARTY && !isLoopback(data.redirect_to)) {{
    showNext(data.redirect_to, data.first_job);
    return;
  }}
  if (ok && data.redirect_to) {{
    if (approved && isLoopback(data.redirect_to) && !FIRST_PARTY) {{
      const at = Date.now();
      try {{ sessionStorage.setItem(CB_STORE, JSON.stringify({{url: data.redirect_to, at}})); }} catch (e) {{}}
      showDone(data.redirect_to, at, false);
      setTimeout(() => {{ location.href = data.redirect_to; }}, 3000);
      return;
    }}
    location.href = data.redirect_to; return;
  }}
  // RouterGrowth's own app approves without showing the screen: show it to say why.
  if (FIRST_PARTY) {{ note(''); passing(false); show('consent', true); show('first-party-grant', false); show('deny', false); }}
  $('err2').textContent = errmsg(data, 'Could not complete authorization.');
}}
$('approve').onclick = () => decide(true);
$('deny').onclick = () => decide(false);
</script>
"""
    return _page(f"Connect {client_name}", inner, aside=aside, head=head)
