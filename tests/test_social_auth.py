from urllib.parse import parse_qs, urlparse
from datetime import datetime, timedelta, timezone

import httpx
import pytest


@pytest.fixture
def configured(client, monkeypatch):
    from app.config import get_settings
    s = get_settings()
    for p in ("google", "github"):
        monkeypatch.setattr(s, p + "_client_id", p + "-client")
        monkeypatch.setattr(s, p + "_client_secret", "server-secret")
    return client


def begin(client, provider="google", **params):
    from app.social_auth import challenge
    verifier = "v" * 43
    r = client.get(f"/v1/auth/social/{provider}/start", params={"handoff_challenge": challenge(verifier), **params}, follow_redirects=False)
    assert r.status_code == 303
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"]
    assert "server-secret" not in r.headers["location"]
    assert "HttpOnly" in r.headers["set-cookie"]
    return q["state"][0], verifier


def callback(client, state, provider="google", **params):
    r = client.get(f"/v1/auth/social/{provider}/callback", params={"state": state, "code": "provider-code", **params}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    return parse_qs(urlparse(r.headers["location"]).fragment)


def fake_identity(monkeypatch, email="person@gmail.com", subject="google-person", authoritative=True):
    from app import social_auth
    monkeypatch.setattr(social_auth, "provider_identity", lambda *args: dict(
        email=email, subject=subject, name="Person", authoritative_email=authoritative))


def login(client, monkeypatch, **identity):
    fake_identity(monkeypatch, **identity)
    state, verifier = begin(client)
    q = callback(client, state)
    return client.post("/v1/auth/social/exchange", json={"ticket": q["social_ticket"][0], "verifier": verifier})


def test_disabled_providers(client):
    assert client.get("/v1/auth/social/providers").json() == {"providers": []}
    assert client.get("/v1/auth/social/unknown/start", params={"handoff_challenge": "a"*43}).status_code == 400
    r = client.get("/v1/auth/social/google/start", params={"handoff_challenge": "a"*43}, follow_redirects=False)
    assert "social_error=unavailable" in r.headers["location"]


def test_signup_login_and_stable_identity(configured, monkeypatch):
    c = configured
    assert c.get("/v1/auth/social/providers").json()["providers"] == ["google", "github"]
    r = login(c, monkeypatch)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["created"] is True
    h = {"Authorization": "Bearer " + data["session_token"]}
    assert c.get("/v1/wallet", headers=h).json()["balance"] == "1"
    r = login(c, monkeypatch, email="changed@gmail.com")
    assert r.json()["created"] is False
    assert r.json()["organization"] == data["organization"]
    from app.db import SessionLocal
    from app.models import User, WalletLedgerEntry, ApiKey
    with SessionLocal() as db:
        assert db.query(User).count() == 1
        assert db.query(WalletLedgerEntry).count() == 1
        assert db.query(ApiKey).count() == 0


def test_links_verified_existing_account(configured, monkeypatch):
    c = configured
    code = c.post("/v1/auth/request-code", json={"email": "person@gmail.com"}).json()["dev_code"]
    original = c.post("/v1/auth/verify-code", json={"email": "person@gmail.com", "code": code, "organization_name": "Existing"}).json()
    result = login(c, monkeypatch).json()
    assert result["created"] is False
    assert result["organization"] == original["organization"]


def test_state_cookie_expiry_and_cancellation(configured, monkeypatch):
    c = configured
    fake_identity(monkeypatch)
    state, _ = begin(c)
    cookie = c.cookies.get("rg_social_google")
    def restore():
        c.cookies.clear()
        c.cookies.set("rg_social_google", cookie, domain="testserver.local", path="/v1/auth/social")
    c.cookies.clear()
    assert callback(c, state)["social_error"] == ["invalid_state"]
    restore()
    assert callback(c, "wrong")["social_error"] == ["invalid_state"]
    restore()
    assert callback(c, state, error="access_denied")["social_error"] == ["cancelled"]
    restore()
    assert callback(c, state)["social_error"] == ["expired"]
    c.cookies.clear()
    state, _ = begin(c)
    from app.db import SessionLocal
    from app.models import SocialLoginAttempt
    with SessionLocal() as db:
        db.query(SocialLoginAttempt).update({"expires_at": datetime.now(timezone.utc)-timedelta(minutes=1)})
        db.commit()
    assert callback(c, state)["social_error"] == ["expired"]


def test_handoff_proof_replay_and_expiry(configured, monkeypatch):
    c = configured
    fake_identity(monkeypatch)
    state, verifier = begin(c)
    q = callback(c, state)
    ticket = q["social_ticket"][0]
    assert "rg_sess_" not in str(q)
    assert c.post("/v1/auth/social/exchange", json={"ticket": ticket, "verifier": "x"*43}).status_code == 400
    assert c.post("/v1/auth/social/exchange", json={"ticket": ticket, "verifier": verifier}).status_code == 200
    assert c.post("/v1/auth/social/exchange", json={"ticket": ticket, "verifier": verifier}).status_code == 400
    state, verifier = begin(c)
    ticket = callback(c, state)["social_ticket"][0]
    from app.db import SessionLocal
    from app.models import SocialLoginAttempt
    with SessionLocal() as db:
        db.query(SocialLoginAttempt).update({"expires_at": datetime.now(timezone.utc)-timedelta(minutes=1)})
        db.commit()
    assert c.post("/v1/auth/social/exchange", json={"ticket": ticket, "verifier": verifier}).status_code == 400


def test_google_non_authoritative_email_rejected(configured, monkeypatch):
    r = login(configured, monkeypatch, email="person@example.com", authoritative=False)
    assert r.status_code == 400
    from app.db import SessionLocal
    from app.models import User
    with SessionLocal() as db:
        assert db.query(User).count() == 0


def test_signup_quota(configured, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "rate_limits_enabled", True)
    monkeypatch.setattr(get_settings(), "signups_per_ip_per_day", 1)
    assert login(configured, monkeypatch).status_code == 200
    assert login(configured, monkeypatch, email="another@gmail.com", subject="another").status_code == 429
    from app.db import SessionLocal
    from app.models import User, SocialIdentity
    with SessionLocal() as db:
        assert db.query(User).count() == 1
        assert db.query(SocialIdentity).count() == 1


@pytest.mark.parametrize("provider", ["google", "github"])
def test_real_identity_fetch_with_mocked_http(configured, monkeypatch, provider):
    from app import social_auth
    RealClient = httpx.Client
    calls = []
    def handler(request):
        calls.append(request)
        if request.method == "POST":
            assert b"code_verifier=" in request.content
            assert b"server-secret" in request.content
            return httpx.Response(200, json={"access_token": "provider-secret"})
        assert request.headers["authorization"] == "Bearer provider-secret"
        if request.url.path == "/user/emails":
            return httpx.Response(200, json=[{"email": "person@gmail.com", "primary": True, "verified": True}])
        if provider == "github":
            return httpx.Response(200, json={"id": 42, "login": "person", "email": None})
        return httpx.Response(200, json={"sub": "42", "email": "person@gmail.com", "email_verified": True})
    monkeypatch.setattr(social_auth.httpx, "Client", lambda **kwargs: RealClient(transport=httpx.MockTransport(handler), **kwargs))
    state, verifier = begin(configured, provider)
    ticket = callback(configured, state, provider)["social_ticket"][0]
    result = configured.post("/v1/auth/social/exchange", json={"ticket": ticket, "verifier": verifier})
    assert result.status_code == 200, result.text
    assert len(calls) == (3 if provider == "github" else 2)


@pytest.mark.parametrize("provider", ["google", "github"])
def test_unverified_provider_email_rejected(configured, monkeypatch, provider):
    from app import social_auth
    RealClient = httpx.Client
    def handler(request):
        if request.method == "POST": return httpx.Response(200, json={"access_token": "secret"})
        if request.url.path == "/user/emails": return httpx.Response(200, json=[{"email": "x@gmail.com", "primary": True, "verified": False}])
        return httpx.Response(200, json={"id": 42, "sub": "42", "email": "x@gmail.com", "email_verified": False})
    monkeypatch.setattr(social_auth.httpx, "Client", lambda **kwargs: RealClient(transport=httpx.MockTransport(handler), **kwargs))
    state, _ = begin(configured, provider)
    assert callback(configured, state, provider)["social_error"] == ["provider_failed"]


def test_return_to_brings_the_consent_page_back(configured, monkeypatch):
    from app.config import get_settings
    api = get_settings().public_web_url.rstrip("/")
    fake_identity(monkeypatch)
    consent = "/oauth/authorize?client_id=rgc_x&redirect_uri=https%3A%2F%2Fclaude.ai%2Fcb&state=s"
    state, verifier = begin(configured, return_to=consent)
    r = configured.get("/v1/auth/social/google/callback", params={"state": state, "code": "provider-code"}, follow_redirects=False)
    location = r.headers["location"]
    assert location.startswith(api + consent + "#social_ticket="), location
    ticket = parse_qs(urlparse(location).fragment)["social_ticket"][0]
    assert configured.post("/v1/auth/social/exchange", json={"ticket": ticket, "verifier": verifier}).status_code == 200
    state, _ = begin(configured, return_to=consent)
    r = configured.get("/v1/auth/social/google/callback", params={"state": state, "error": "access_denied"}, follow_redirects=False)
    assert r.headers["location"].startswith(api + consent + "#social_error=cancelled")


def test_return_to_only_accepts_the_consent_page(configured, monkeypatch):
    from app.config import get_settings
    web = get_settings().public_web_url.rstrip("/")
    fake_identity(monkeypatch)
    for bad in ("https://evil.example/oauth/authorize?x=1", "//evil.example/oauth/authorize?x=1",
                "/dashboard", "/oauth/authorize", "/oauth/authorize?a=1\nLocation: x"):
        state, _ = begin(configured, return_to=bad)
        r = configured.get("/v1/auth/social/google/callback", params={"state": state, "code": "provider-code"}, follow_redirects=False)
        assert r.headers["location"].startswith(web + "/dashboard#social_ticket="), bad
    r = configured.get("/v1/auth/social/google/start", params={"handoff_challenge": "a" * 43, "return_to": "x" * 5000}, follow_redirects=False)
    assert r.status_code == 400


def test_social_does_not_attach_to_unproven_password_account(configured, monkeypatch):
    c = configured
    assert c.post("/v1/auth/password/signup", json={"email": "person@gmail.com", "password": "squatter-pass"}).status_code == 200
    r = login(c, monkeypatch)
    assert r.status_code == 400 and "password" in r.json()["error"]["message"]
    code = c.post("/v1/auth/request-code", json={"email": "person@gmail.com"}).json()["dev_code"]
    assert c.post("/v1/auth/verify-code", json={"email": "person@gmail.com", "code": code}).status_code == 200
    assert login(c, monkeypatch).json()["created"] is False


