
from urllib.parse import parse_qs, urlparse

from conftest import CLAUDE_REDIRECT, pkce_pair, run_oauth_flow


def register(client, uris=(CLAUDE_REDIRECT,), name="Claude"):
    r = client.post("/oauth/register", json={"redirect_uris": list(uris), "client_name": name})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def authorize_params(client_id, challenge, **over):
    params = {"response_type": "code", "client_id": client_id,
              "redirect_uri": CLAUDE_REDIRECT, "code_challenge": challenge,
              "code_challenge_method": "S256", "state": "st-1", "scope": "mcp"}
    params.update(over)
    return params



def test_protected_resource_metadata_points_at_the_auth_server(client):
    r = client.get("/.well-known/oauth-protected-resource")
    assert r.status_code == 200
    doc = r.json()
    assert doc["resource"].endswith("/mcp")
    assert doc["authorization_servers"] == [doc["resource"][: -len("/mcp")]]
    assert doc["scopes_supported"] == ["mcp"]
    assert client.get("/.well-known/oauth-protected-resource/mcp").json() == doc


def test_authorization_server_metadata(client):
    doc = client.get("/.well-known/oauth-authorization-server").json()
    issuer = doc["issuer"]
    assert doc["authorization_endpoint"] == f"{issuer}/oauth/authorize"
    assert doc["token_endpoint"] == f"{issuer}/oauth/token"
    assert doc["registration_endpoint"] == f"{issuer}/oauth/register"
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert doc["token_endpoint_auth_methods_supported"] == ["none"]
    assert "authorization_response_iss_parameter_supported" not in doc
    assert client.get("/.well-known/openid-configuration").json() == doc



def test_registration_requires_a_sane_redirect_uri(client):
    assert client.post("/oauth/register", json={"redirect_uris": []}).status_code == 400
    bad = client.post("/oauth/register", json={"redirect_uris": ["http://evil.example.com/cb"]})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_redirect_uri"
    for uri in ("https://claude.ai/api/mcp/auth_callback", "http://localhost:5173/cb", "cursor://cb"):
        assert client.post("/oauth/register", json={"redirect_uris": [uri]}).status_code == 201


def test_registration_returns_a_public_client(client):
    r = client.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT],
                                             "client_name": "Claude"})
    body = r.json()
    assert body["client_id"].startswith("rgc_")
    assert "client_secret" not in body
    assert body["token_endpoint_auth_method"] == "none"



def test_authorize_rejects_unknown_client_and_redirect_without_redirecting(client):
    _, challenge = pkce_pair()
    r = client.get("/oauth/authorize", params=authorize_params("rgc_nope", challenge),
                   follow_redirects=False)
    assert r.status_code == 400 and "not registered" in r.text

    client_id = register(client)
    r = client.get("/oauth/authorize",
                   params=authorize_params(client_id, challenge,
                                           redirect_uri="https://evil.example.com/cb"),
                   follow_redirects=False)
    assert r.status_code == 400 and "location" not in {k.lower() for k in r.headers}


def test_authorize_requires_pkce_and_code_response_type(client):
    client_id = register(client)
    _, challenge = pkce_pair()

    r = client.get("/oauth/authorize",
                   params=authorize_params(client_id, challenge, response_type="token"),
                   follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["unsupported_response_type"] and q["state"] == ["st-1"]

    params = authorize_params(client_id, challenge)
    del params["code_challenge"]
    r = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_request"]

    r = client.get("/oauth/authorize",
                   params=authorize_params(client_id, challenge, code_challenge_method="plain"),
                   follow_redirects=False)
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_request"]


def test_authorize_renders_a_consent_page(client):
    client_id = register(client, name="Claude")
    _, challenge = pkce_pair()
    r = client.get("/oauth/authorize", params=authorize_params(client_id, challenge))
    assert r.status_code == 200
    assert "Connect Claude" in r.text
    assert "Authorize" in r.text and "Deny" in r.text
    assert "noindex" in r.text
    assert r.text.index('id="cfgdata"') < r.text.index("getElementById('cfgdata')")


def test_consent_page_config_is_parseable_json(client):
    import json
    import re

    client_id = register(client)
    _, challenge = pkce_pair()
    nasty = '</script><img src=x onerror=alert(1)>"&\''
    r = client.get("/oauth/authorize",
                   params=authorize_params(client_id, challenge, state=nasty))
    assert r.status_code == 200
    block = re.search(r'<script type="application/json" id="cfgdata">(.*?)</script>',
                      r.text, re.S).group(1)
    cfg = json.loads(block)
    assert cfg["state"] == nasty
    assert cfg["client_id"] == client_id
    assert "</script>" not in block


def test_loopback_redirect_gets_a_copyable_callback_for_agents_on_a_server(client):
    import json
    import re

    _, challenge = pkce_pair()
    loop = "http://127.0.0.1:54007/callback"
    hostile = 'Hermes</script><b>"&'
    client_id = register(client, uris=(loop,), name=hostile)
    r = client.get("/oauth/authorize", params=authorize_params(client_id, challenge, redirect_uri=loop))
    assert r.status_code == 200
    assert 'id="done"' in r.text and 'id="cb-copy"' in r.text
    assert "runs on a server instead, the next screen gives you a link to paste into it" in r.text
    block = re.search(r'<script type="application/json" id="appname">(.*?)</script>', r.text, re.S).group(1)
    assert json.loads(block) == hostile and "</script>" not in block

    web = client.get("/oauth/authorize", params=authorize_params(register(client), challenge))
    assert "runs on a server instead" not in web.text



def test_consent_requires_an_email_verified_session(signed_up):
    client = signed_up["client"]
    client_id = register(client)
    _, challenge = pkce_pair()
    body = {"client_id": client_id, "redirect_uri": CLAUDE_REDIRECT,
            "code_challenge": challenge, "approved": True}

    r = client.post("/oauth/consent", json=body, headers=signed_up["headers"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"

    assert client.post("/oauth/consent", json=body).status_code == 401


def test_consent_revalidates_client_and_redirect(signed_up):
    client = signed_up["client"]
    client_id = register(client)
    _, challenge = pkce_pair()
    sent = client.post("/v1/auth/request-code", json={"email": "dev@example.com"})
    session = client.post("/v1/auth/verify-code", json={
        "email": "dev@example.com", "code": sent.json()["dev_code"]}).json()["session_token"]
    headers = {"Authorization": f"Bearer {session}"}

    r = client.post("/oauth/consent", headers=headers, json={
        "client_id": client_id, "redirect_uri": "https://evil.example.com/cb",
        "code_challenge": challenge, "approved": True})
    assert r.status_code == 400


def test_denying_sends_access_denied_back(signed_up):
    client = signed_up["client"]
    client_id = register(client)
    _, challenge = pkce_pair()
    sent = client.post("/v1/auth/request-code", json={"email": "dev@example.com"})
    session = client.post("/v1/auth/verify-code", json={
        "email": "dev@example.com", "code": sent.json()["dev_code"]}).json()["session_token"]

    r = client.post("/oauth/consent", headers={"Authorization": f"Bearer {session}"}, json={
        "client_id": client_id, "redirect_uri": CLAUDE_REDIRECT, "code_challenge": challenge,
        "state": "st-9", "approved": False})
    q = parse_qs(urlparse(r.json()["redirect_to"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["st-9"]
    issuer = client.get("/.well-known/oauth-authorization-server").json()["issuer"]
    assert q["iss"] == [issuer]



def test_full_flow_issues_a_working_token(signed_up):
    client = signed_up["client"]
    flow = run_oauth_flow(client)
    assert flow["token_type"] == "Bearer"
    assert flow["access_token"].startswith("rg_oauth_")
    assert flow["refresh_token"].startswith("rg_refresh_")
    assert flow["expires_in"] == 86_400
    assert flow["scope"] == "mcp"

    headers = {"Authorization": f"Bearer {flow['access_token']}"}
    me = client.get("/v1/auth/whoami", headers=headers)
    assert me.status_code == 200
    assert me.json()["organization"]["id"] == signed_up["org"]


def test_authorization_code_is_single_use_and_pkce_bound(signed_up):
    client = signed_up["client"]
    flow = run_oauth_flow(client)
    again = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": flow["code"],
        "redirect_uri": CLAUDE_REDIRECT, "client_id": flow["client_id"],
        "code_verifier": flow["verifier"]})
    assert again.status_code == 400 and again.json()["error"] == "invalid_grant"


def test_token_rejects_a_wrong_verifier(signed_up):
    from urllib.parse import parse_qs as pq
    from urllib.parse import urlparse as up

    client = signed_up["client"]
    client_id = register(client)
    verifier, challenge = pkce_pair()
    sent = client.post("/v1/auth/request-code", json={"email": "dev@example.com"})
    session = client.post("/v1/auth/verify-code", json={
        "email": "dev@example.com", "code": sent.json()["dev_code"]}).json()["session_token"]
    approved = client.post("/oauth/consent", headers={"Authorization": f"Bearer {session}"},
                           json={"client_id": client_id, "redirect_uri": CLAUDE_REDIRECT,
                                 "code_challenge": challenge, "approved": True})
    code = pq(up(approved.json()["redirect_to"]).query)["code"][0]

    bad = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE_REDIRECT,
        "client_id": client_id, "code_verifier": "not-the-verifier"})
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"

    bad2 = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": "https://claude.ai/other", "client_id": client_id,
        "code_verifier": verifier})
    assert bad2.status_code == 400 and bad2.json()["error"] == "invalid_grant"


def test_unsupported_grant_type(client):
    r = client.post("/oauth/token", data={"grant_type": "password"})
    assert r.status_code == 400 and r.json()["error"] == "unsupported_grant_type"


def test_refresh_rotates_and_invalidates_the_old_token(signed_up):
    client = signed_up["client"]
    flow = run_oauth_flow(client)

    refreshed = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": flow["refresh_token"],
        "client_id": flow["client_id"]})
    assert refreshed.status_code == 200
    new = refreshed.json()
    assert new["access_token"] != flow["access_token"]
    assert new["refresh_token"] != flow["refresh_token"]

    reused = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": flow["refresh_token"],
        "client_id": flow["client_id"]})
    assert reused.status_code == 400 and reused.json()["error"] == "invalid_grant"
    old = client.get("/v1/wallet", headers={"Authorization": f"Bearer {flow['access_token']}"})
    assert old.status_code == 401

    fresh = client.get("/v1/wallet", headers={"Authorization": f"Bearer {new['access_token']}"})
    assert fresh.status_code == 200


def test_revocation_kills_the_token(signed_up):
    client = signed_up["client"]
    flow = run_oauth_flow(client)
    headers = {"Authorization": f"Bearer {flow['access_token']}"}
    assert client.get("/v1/wallet", headers=headers).status_code == 200

    assert client.post("/oauth/revoke", data={"token": flow["access_token"]}).status_code == 200
    assert client.get("/v1/wallet", headers=headers).status_code == 401
    assert client.post("/oauth/revoke", data={"token": "rg_oauth_unknown"}).status_code == 200


def test_expired_access_token_is_rejected(signed_up):
    from datetime import datetime, timedelta, timezone

    client = signed_up["client"]
    flow = run_oauth_flow(client)
    from app.db import SessionLocal
    from app.models import OAuthToken
    db = SessionLocal()
    row = db.query(OAuthToken).first()
    row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    db.close()

    r = client.get("/v1/wallet", headers={"Authorization": f"Bearer {flow['access_token']}"})
    assert r.status_code == 401
    assert client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": flow["refresh_token"],
        "client_id": flow["client_id"]}).status_code == 200


def test_connected_apps_can_be_listed_and_disconnected(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    flow = run_oauth_flow(client)
    token_headers = {"Authorization": f"Bearer {flow['access_token']}"}

    apps = client.get("/v1/connected-apps", headers=headers).json()["items"]
    assert len(apps) == 1
    assert apps[0]["name"] == "Claude" and apps[0]["client_id"] == flow["client_id"]

    r = client.delete(f"/v1/connected-apps/{apps[0]['id']}", headers=headers)
    assert r.status_code == 200 and r.json()["revoked"] is True

    assert client.get("/v1/wallet", headers=token_headers).status_code == 401
    assert client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": flow["refresh_token"],
        "client_id": flow["client_id"]}).status_code == 400
    assert client.get("/v1/connected-apps", headers=headers).json()["items"] == []


def test_connected_apps_are_scoped_to_the_organization(signed_up):
    client = signed_up["client"]
    run_oauth_flow(client)

    other = client.post("/v1/dev/signup", json={"email": "other@example.com",
                                                "organization_name": "Other"}).json()
    other_headers = {"Authorization": f"Bearer {other['api_key']}"}
    assert client.get("/v1/connected-apps", headers=other_headers).json()["items"] == []

    mine = client.get("/v1/connected-apps", headers=signed_up["headers"]).json()["items"][0]
    assert client.delete(f"/v1/connected-apps/{mine['id']}", headers=other_headers).status_code == 400


def test_first_signin_keeps_the_code_until_the_workspace_is_named(client):
    email = "first-timer@example.com"
    first = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    r = client.post("/v1/auth/verify-code", json={"email": email, "code": first})
    assert r.status_code == 400 and r.json()["error"]["code"] == "org_name_required"

    ok = client.post("/v1/auth/verify-code",
                     json={"email": email, "code": first, "organization_name": "Acme"})
    assert ok.status_code == 200 and ok.json()["created"] is True

    stale = client.post("/v1/auth/verify-code", json={"email": email, "code": first})
    assert stale.status_code == 400 and stale.json()["error"]["code"] == "code_invalid"


def test_new_user_can_sign_up_from_the_consent_page(client):
    flow = run_oauth_flow(client, email="brand-new@example.com",
                          organization_name="Newco")
    who = client.get("/v1/auth/whoami",
                     headers={"Authorization": f"Bearer {flow['access_token']}"})
    assert who.status_code == 200
    assert who.json()["organization"]["name"] == "Newco"


def test_consent_page_offers_every_dashboard_sign_in(client):
    verifier, challenge = pkce_pair()
    reg = client.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT], "client_name": "Claude"})
    page = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": reg.json()["client_id"], "redirect_uri": CLAUDE_REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s", "scope": "mcp"}).text
    for hook in ('id="password"', "/v1/auth/sign-in", 'id="social-google"', 'id="social-github"',
                 "/v1/auth/social/providers", "/v1/auth/social/exchange", "return_to", "social_ticket",
                 "/v1/auth/request-code", "/v1/auth/verify-code"):
        assert hook in page, hook
    assert ".replace(/\\+/g, '-')" in page


def test_password_session_can_approve_a_connection(signed_up):
    c = signed_up["client"]
    code = c.post("/v1/auth/request-code", json={"email": "dev@example.com"}).json()["dev_code"]
    sess = c.post("/v1/auth/verify-code", json={"email": "dev@example.com", "code": code}).json()["session_token"]
    assert c.post("/v1/auth/set-password", json={"password": "correct horse battery"},
                  headers={"Authorization": f"Bearer {sess}"}).status_code == 200
    login = c.post("/v1/auth/sign-in", json={"email": "dev@example.com", "password": "correct horse battery"})
    assert login.status_code == 200, login.text
    token = login.json()["session_token"]

    verifier, challenge = pkce_pair()
    reg = client_id = c.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT], "client_name": "Claude"}).json()["client_id"]
    r = c.post("/oauth/consent", headers={"Authorization": f"Bearer {token}"},
               json={"client_id": client_id, "redirect_uri": CLAUDE_REDIRECT, "code_challenge": challenge,
                     "state": "st", "scope": "mcp", "approved": True})
    assert r.status_code == 200, r.text
    code = parse_qs(urlparse(r.json()["redirect_to"]).query)["code"][0]
    tok = c.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": client_id,
                                       "redirect_uri": CLAUDE_REDIRECT, "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    me = c.get("/v1/auth/whoami", headers={"Authorization": "Bearer " + tok.json()["access_token"]})
    assert me.status_code == 200 and me.json()["organization"]["id"] == signed_up["org"]


def test_first_party_client_skips_the_third_party_consent(client, monkeypatch):
    from app.config import get_settings

    chat_id = register(client, name="RouterGrowth Chat")
    other_id = register(client, name="Some Agent")
    monkeypatch.setattr(get_settings(), "first_party_oauth_clients", f" {chat_id} , rgc_other ")
    _, challenge = pkce_pair()

    own = client.get("/oauth/authorize", params=authorize_params(chat_id, challenge))
    assert own.status_code == 200
    assert '<script type="application/json" id="firstparty">true</script>' in own.text
    assert "Sign in to RouterGrowth" in own.text and "Connect RouterGrowth Chat" not in own.text.split("<h1>")[1][:60]

    other = client.get("/oauth/authorize", params=authorize_params(other_id, challenge))
    assert '<script type="application/json" id="firstparty">false</script>' in other.text
    assert "Connect Some Agent" in other.text and "Any app can register under any name" in other.text


def _token_for_session(client, session_token, client_id):
    verifier, challenge = pkce_pair()
    approved = client.post("/oauth/consent", headers={"Authorization": f"Bearer {session_token}"},
                           json={"client_id": client_id, "redirect_uri": CLAUDE_REDIRECT,
                                 "code_challenge": challenge, "scope": "mcp", "state": "s",
                                 "approved": True})
    assert approved.status_code == 200, approved.text
    code = parse_qs(urlparse(approved.json()["redirect_to"]).query)["code"][0]
    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE_REDIRECT,
        "client_id": client_id, "code_verifier": verifier})
    assert token.status_code == 200, token.text
    return token.json()["access_token"]


def test_own_chat_can_verify_the_email_other_apps_cannot(client, monkeypatch):
    from app.config import get_settings

    chat_id = register(client, name="RouterGrowth Chat")
    other_id = register(client, name="Some Agent")
    monkeypatch.setattr(get_settings(), "first_party_oauth_clients", chat_id)
    session = client.post("/v1/auth/password/signup",
                          json={"email": "new@example.com", "password": "first-password"}).json()["session_token"]
    chat = {"Authorization": "Bearer " + _token_for_session(client, session, chat_id)}
    other = {"Authorization": "Bearer " + _token_for_session(client, session, other_id)}

    me = client.get("/v1/auth/whoami", headers=chat).json()
    assert me["user"]["email_verified"] is False and me["locked"] is True
    assert "locked" not in client.get("/v1/auth/whoami", headers=other).json()
    assert client.post("/v1/auth/verify-email/send", headers=other).status_code == 403

    code = client.post("/v1/auth/verify-email/send", headers=chat).json()["dev_code"]
    ok = client.post("/v1/auth/verify-email/confirm", headers=chat, json={"code": code})
    assert ok.status_code == 200 and ok.json()["promotional_credit"] == {"amount": "1", "currency": "USD"}
    me = client.get("/v1/auth/whoami", headers=chat).json()
    assert me["user"]["email_verified"] is True and me["locked"] is False
    assert client.post("/v1/api-keys", headers=other, json={"name": "k", "environment": "test"}).status_code == 403
    for headers in (chat, other):
        assert client.post("/v1/auth/set-password", headers=headers,
                           json={"password": "another-password"}).status_code == 403
