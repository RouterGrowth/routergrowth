import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DATABASE_URL"] = "sqlite://"
os.environ["STRIPE_SECRET_KEY"] = ""
os.environ["STRIPE_WEBHOOK_SECRET"] = ""
os.environ["PROMOTIONAL_CREDIT_MICRO"] = "1000000"
os.environ["RESEND_API_KEY"] = ""
os.environ["RATE_LIMITS_ENABLED"] = "0"
os.environ["TRIAL_RATE_DAYS"] = "0"
os.environ["SIGNUP_MAIL_CHECK"] = "0"
os.environ["BACKLOOP_URL"] = ""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool


@pytest.fixture()
def client(monkeypatch, tmp_path):
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path}/test.db"
    for mod in list(sys.modules):
        if mod.startswith("app"):
            del sys.modules[mod]
    from app.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def reference_rate(request, monkeypatch):
    if "client" in request.fixturenames:
        request.getfixturevalue("client")
    from app import pricing
    from app.adapters import endpoint
    monkeypatch.setattr(pricing, "PAYG_MARKUP_BPS", pricing.MARKUP_BPS)
    monkeypatch.setattr(endpoint, "PAYG_MARKUP_BPS", pricing.MARKUP_BPS)


CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def pkce_pair(verifier: str = "verifier-" + "x" * 50) -> tuple[str, str]:
    import base64
    import hashlib
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def run_oauth_flow(client, email="dev@example.com", organization_name=None,
                   redirect_uri=CLAUDE_REDIRECT):
    from urllib.parse import parse_qs, urlparse

    verifier, challenge = pkce_pair()
    reg = client.post("/oauth/register",
                      json={"redirect_uris": [redirect_uri], "client_name": "Claude"})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
              "code_challenge": challenge, "code_challenge_method": "S256",
              "state": "st-123", "scope": "mcp"}
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text

    sent = client.post("/v1/auth/request-code", json={"email": email})
    assert sent.status_code == 200, sent.text
    body = {"email": email, "code": sent.json()["dev_code"]}
    if organization_name:
        body["organization_name"] = organization_name
    verified = client.post("/v1/auth/verify-code", json=body)
    assert verified.status_code == 200, verified.text
    session_token = verified.json()["session_token"]

    approved = client.post("/oauth/consent", headers={"Authorization": f"Bearer {session_token}"},
                           json={"client_id": client_id, "redirect_uri": redirect_uri,
                                 "code_challenge": challenge, "scope": "mcp",
                                 "state": "st-123", "approved": True})
    assert approved.status_code == 200, approved.text
    query = parse_qs(urlparse(approved.json()["redirect_to"]).query)
    assert query["state"] == ["st-123"]
    assert query["iss"] == [client.get("/.well-known/oauth-authorization-server").json()["issuer"]]
    code = query["code"][0]

    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
        "client_id": client_id, "code_verifier": verifier})
    assert token.status_code == 200, token.text
    return {"client_id": client_id, "verifier": verifier, "challenge": challenge,
            "code": code, "session_token": session_token, **token.json()}


@pytest.fixture()
def oauth_token(signed_up):
    return run_oauth_flow(signed_up["client"])


@pytest.fixture()
def signed_up(client):
    r = client.post("/v1/dev/signup", json={"email": "dev@example.com", "organization_name": "Acme"})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"client": client, "key": data["api_key"], "org": data["organization_id"],
            "headers": {"Authorization": f"Bearer {data['api_key']}"}}
