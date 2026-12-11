from urllib.parse import parse_qs, urlparse


def _sign_up(client, email, org="Acme"):
    code = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    r = client.post("/v1/auth/verify-code", json={"email": email, "code": code, "organization_name": org})
    assert r.status_code == 200, r.text
    return r.json()


def _sign_in_code(client, email):
    code = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    return client.post("/v1/auth/verify-code", json={"email": email, "code": code})


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _invite(client, token, email, role="member"):
    r = client.post("/v1/team/invites", json={"email": email, "role": role}, headers=_h(token))
    assert r.status_code == 201, r.text
    body = r.json()
    return body, parse_qs(urlparse(body["dev_link"]).fragment)["invite"][0]


def _team_with_member(client):
    owner = _sign_up(client, "owner@acme.com")
    _, link = _invite(client, owner["session_token"], "sam@acme.com")
    joined = client.post("/v1/team/invites/claim", json={"token": link, "password": "longenough1"})
    assert joined.status_code == 200, joined.text
    return owner, joined.json()


def test_new_person_joins_from_the_link_and_sees_the_team(client):
    owner, member = _team_with_member(client)
    assert member["organization"]["id"] == owner["organization"]["id"]
    assert member["role"] == "member"
    me = client.get("/v1/auth/whoami", headers=_h(member["session_token"])).json()
    assert me["organization"]["id"] == owner["organization"]["id"] and me["role"] == "member"
    t = client.get("/v1/team", headers=_h(member["session_token"])).json()
    assert [(m["email"], m["role"]) for m in t["members"]] == [("owner@acme.com", "owner"), ("sam@acme.com", "member")]
    assert t["can_manage"] is False
    again = client.post("/v1/auth/sign-in", json={"email": "sam@acme.com", "password": "longenough1"})
    assert again.status_code == 200 and again.json()["organization"]["id"] == owner["organization"]["id"]


def test_link_works_once_and_a_new_invite_replaces_the_old(client):
    owner = _sign_up(client, "owner@acme.com")
    _, first = _invite(client, owner["session_token"], "sam@acme.com")
    _, second = _invite(client, owner["session_token"], "sam@acme.com")
    assert client.get("/v1/team/invites/lookup", params={"token": first}).status_code == 404
    look = client.get("/v1/team/invites/lookup", params={"token": second}).json()
    assert look["organization"]["name"] == "Acme" and look["account"] == "new" and look["invited_by"] == "owner@acme.com"
    assert client.post("/v1/team/invites/claim", json={"token": second, "password": "longenough1"}).status_code == 200
    assert client.post("/v1/team/invites/claim", json={"token": second, "password": "longenough1"}).status_code == 404
    assert len(client.get("/v1/team", headers=_h(owner["session_token"])).json()["invites"]) == 0


def test_members_cannot_touch_billing_or_the_team(client):
    owner, member = _team_with_member(client)
    h = _h(member["session_token"])
    for method, path, body in [("post", "/v1/wallet/topups/checkout", {"amount": "20"}),
                               ("post", "/v1/spend-guard", {"enabled": True, "daily_limit": "5"}),
                               ("post", "/v1/plan", {"plan": "starter"}),
                               ("post", "/v1/plan/cancel", None),
                               ("get", "/v1/wallet/invoices", None),
                               ("post", "/v1/team/invites", {"email": "x@acme.com"})]:
        r = getattr(client, method)(path, headers=h, **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (path, r.text)
    key = client.post("/v1/api-keys", json={"name": "sam agent", "environment": "test"}, headers=h).json()["api_key"]
    r = client.post("/v1/spend-guard", json={"enabled": True, "daily_limit": "5"}, headers=_h(key))
    assert r.status_code == 403
    assert client.post("/v1/spend-guard", json={"enabled": True, "daily_limit": "5"},
                       headers=_h(owner["session_token"])).status_code == 200
    r = client.patch(f"/v1/team/members/{_uid(client, member)}", json={"role": "admin"}, headers=_h(owner["session_token"]))
    assert r.status_code == 200
    assert client.post("/v1/spend-guard", json={"enabled": True, "daily_limit": "6"}, headers=_h(key)).status_code == 200


def _uid(client, signed_in):
    return client.get("/v1/auth/whoami", headers=_h(signed_in["session_token"])).json()["user"]["id"]


def test_members_revoke_only_their_own_keys(client):
    owner, member = _team_with_member(client)
    ok = client.post("/v1/api-keys", json={"name": "owner", "environment": "test"}, headers=_h(owner["session_token"])).json()
    mk = client.post("/v1/api-keys", json={"name": "sam", "environment": "test"}, headers=_h(member["session_token"])).json()
    listing = {k["name"]: k["created_by"] for k in client.get("/v1/api-keys", headers=_h(owner["session_token"])).json()["items"]}
    assert listing == {"owner": "owner@acme.com", "sam": "sam@acme.com"}
    assert client.delete(f"/v1/api-keys/{ok['id']}", headers=_h(member["session_token"])).status_code == 403
    assert client.delete(f"/v1/api-keys/{mk['id']}", headers=_h(member["session_token"])).status_code == 200


def test_existing_user_joins_with_the_link_then_switches(client):
    owner = _sign_up(client, "owner@acme.com")
    other = _sign_up(client, "lee@lee.io", org="Lee's own")
    _, link = _invite(client, owner["session_token"], "lee@lee.io", role="admin")
    assert client.get("/v1/team/invites/lookup", params={"token": link}).json()["account"] == "existing"
    assert client.post("/v1/team/invites/claim", json={"token": link, "password": "longenough1"}).status_code == 409
    joined = client.post("/v1/team/invites/accept", json={"token": link}, headers=_h(other["session_token"]))
    assert joined.status_code == 200, joined.text
    j = joined.json()
    assert j["organization"]["id"] == owner["organization"]["id"] and j["role"] == "admin"
    assert client.get("/v1/auth/whoami", headers=_h(other["session_token"])).status_code == 401
    ws = client.get("/v1/workspaces", headers=_h(j["session_token"])).json()
    assert {w["name"]: w["current"] for w in ws["items"]} == {"Lee's own": False, "Acme": True}
    back = client.post("/v1/workspaces/switch", json={"organization_id": other["organization"]["id"]},
                       headers=_h(j["session_token"]))
    assert back.status_code == 200 and back.json()["organization"]["name"] == "Lee's own"
    landed = _sign_in_code(client, "lee@lee.io").json()
    assert landed["organization"]["name"] == "Lee's own"
    stranger = _sign_up(client, "x@x.io", org="X")
    r = client.post("/v1/workspaces/switch", json={"organization_id": stranger["organization"]["id"]},
                    headers=_h(landed["session_token"]))
    assert r.status_code == 404


def test_invite_for_someone_else_is_refused(client):
    owner = _sign_up(client, "owner@acme.com")
    other = _sign_up(client, "lee@lee.io", org="Lee")
    _, link = _invite(client, owner["session_token"], "sam@acme.com")
    r = client.post("/v1/team/invites/accept", json={"token": link}, headers=_h(other["session_token"]))
    assert r.status_code == 403 and "sam@acme.com" in r.json()["error"]["message"]


def test_dashboard_lists_invites_to_a_proven_address(client):
    owner = _sign_up(client, "owner@acme.com")
    other = _sign_up(client, "lee@lee.io", org="Lee")
    inv, _ = _invite(client, owner["session_token"], "lee@lee.io")
    ws = client.get("/v1/workspaces", headers=_h(other["session_token"])).json()
    assert [i["organization"]["name"] for i in ws["invites"]] == ["Acme"]
    r = client.post(f"/v1/team/invites/{inv['id']}/accept", headers=_h(other["session_token"]))
    assert r.status_code == 200 and r.json()["organization"]["name"] == "Acme"


def test_first_code_sign_in_joins_the_inviting_workspace(client):
    owner = _sign_up(client, "owner@acme.com")
    _invite(client, owner["session_token"], "new@acme.com")
    r = _sign_in_code(client, "new@acme.com")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["organization"]["id"] == owner["organization"]["id"] and body["created"] is False
    assert "promotional_credit" not in body


def test_unverified_accounts_cannot_invite(client):
    r = client.post("/v1/auth/password/signup", json={"email": "quick@acme.com", "password": "longenough1",
                                                       "organization_name": "Quick"})
    assert r.status_code == 200, r.text
    r = client.post("/v1/team/invites", json={"email": "a@acme.com"}, headers=_h(r.json()["session_token"]))
    assert r.status_code == 403 and r.json()["error"]["code"] == "email_unverified"


def test_removal_ends_access_and_the_owner_stays(client):
    owner, member = _team_with_member(client)
    mid = _uid(client, member)
    key = client.post("/v1/api-keys", json={"name": "sam", "environment": "test"}, headers=_h(member["session_token"])).json()
    oid = _uid(client, owner)
    assert client.delete(f"/v1/team/members/{oid}", headers=_h(member["session_token"])).status_code == 403
    assert client.delete(f"/v1/team/members/{oid}", headers=_h(owner["session_token"])).status_code == 403
    r = client.delete(f"/v1/team/members/{mid}", headers=_h(owner["session_token"]))
    assert r.status_code == 200
    assert client.get("/v1/auth/whoami", headers=_h(member["session_token"])).status_code == 401
    assert client.get("/v1/wallet", headers=_h(key["api_key"])).status_code == 401
    assert [m["email"] for m in client.get("/v1/team", headers=_h(owner["session_token"])).json()["members"]] == ["owner@acme.com"]


def test_a_member_can_leave(client):
    owner, member = _team_with_member(client)
    r = client.delete(f"/v1/team/members/{_uid(client, member)}", headers=_h(member["session_token"]))
    assert r.status_code == 200 and r.json()["signed_out"] is True
    assert client.get("/v1/auth/whoami", headers=_h(member["session_token"])).status_code == 401


def _connect(client, session_token, organization_id=None, first_party=False, monkeypatch=None):
    from conftest import CLAUDE_REDIRECT, pkce_pair
    verifier, challenge = pkce_pair()
    client_id = client.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT],
                                                     "client_name": "App"}).json()["client_id"]
    if first_party:
        from app.config import get_settings
        monkeypatch.setattr(get_settings(), "first_party_oauth_clients", client_id)
    body = {"client_id": client_id, "redirect_uri": CLAUDE_REDIRECT, "code_challenge": challenge,
            "scope": "mcp", "state": "s", "approved": True}
    if organization_id:
        body["organization_id"] = organization_id
    r = client.post("/oauth/consent", json=body, headers=_h(session_token))
    if r.status_code != 200:
        return r
    code = parse_qs(urlparse(r.json()["redirect_to"]).query)["code"][0]
    return client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                             "redirect_uri": CLAUDE_REDIRECT, "client_id": client_id,
                                             "code_verifier": verifier})


def test_an_app_connects_the_workspace_picked_on_consent(client, monkeypatch):
    owner = _sign_up(client, "owner@acme.com")
    lee = _sign_up(client, "lee@lee.io", org="Lee")
    _, link = _invite(client, owner["session_token"], "lee@lee.io")
    joined = client.post("/v1/team/invites/accept", json={"token": link}, headers=_h(lee["session_token"])).json()
    back = client.post("/v1/workspaces/switch", json={"organization_id": lee["organization"]["id"]},
                       headers=_h(joined["session_token"])).json()
    tok = _connect(client, back["session_token"], owner["organization"]["id"], first_party=True,
                   monkeypatch=monkeypatch)
    assert tok.status_code == 200, tok.text
    me = client.get("/v1/auth/whoami", headers=_h(tok.json()["access_token"])).json()
    assert me["organization"]["id"] == owner["organization"]["id"] and me["role"] == "member"
    ws = client.get("/v1/workspaces", headers=_h(tok.json()["access_token"])).json()
    assert {w["name"]: w["current"] for w in ws["items"]} == {"Lee": False, "Acme": True}
    stranger = _sign_up(client, "x@x.io", org="X")
    r = _connect(client, back["session_token"], stranger["organization"]["id"])
    assert r.status_code == 403


def test_a_third_party_app_cannot_list_workspaces(client):
    owner = _sign_up(client, "owner@acme.com")
    tok = _connect(client, owner["session_token"])
    assert client.get("/v1/workspaces", headers=_h(tok.json()["access_token"])).status_code == 403


def test_authorize_passes_a_requested_workspace_to_consent(client):
    from conftest import CLAUDE_REDIRECT, pkce_pair
    _, challenge = pkce_pair()
    cid = client.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT], "client_name": "App"}).json()["client_id"]
    params = {"response_type": "code", "client_id": cid, "redirect_uri": CLAUDE_REDIRECT, "code_challenge": challenge,
              "code_challenge_method": "S256", "state": "s", "scope": "mcp"}
    org = "org_" + "a" * 32
    page = client.get("/oauth/authorize", params={**params, "workspace": org}).text
    assert f'"organization_id": "{org}"' in page
    junk = client.get("/oauth/authorize", params={**params, "workspace": "org_x<script>"}).text
    assert "org_x" not in junk
