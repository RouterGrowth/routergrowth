from test_team import _connect, _h, _team_with_member, _uid


def _app(client, who, monkeypatch):
    return _connect(client, who["session_token"], first_party=True, monkeypatch=monkeypatch).json()["access_token"]




def test_a_member_signed_in_to_the_app_gets_no_billing_or_team_changes(client, monkeypatch):
    owner, member = _team_with_member(client)
    app = _app(client, member, monkeypatch)
    assert client.get("/v1/plan", headers=_h(app)).status_code == 200
    for method, path, body in (("post", "/v1/plan", {"plan": "starter"}), ("post", "/v1/plan/cancel", None),
                               ("post", "/v1/plan/portal", None), ("get", "/v1/wallet/invoices", None),
                               ("post", "/v1/wallet/auto-topup", {"enabled": False}),
                               ("post", "/v1/wallet/topups/checkout", {"amount": "10"}),
                               ("post", "/v1/spend-guard", {"enabled": True}),
                               ("post", "/v1/team/invites", {"email": "kim@acme.com"}),
                               ("post", "/v1/webhooks", {"url": "https://example.com/hook"})):
        r = getattr(client, method)(path, headers=_h(app), **({"json": body} if body is not None else {}))
        assert r.status_code == 403 and "admins" in r.json()["error"]["message"], (path, r.text)
    assert client.patch(f"/v1/team/members/{_uid(client, owner)}", json={"role": "member"},
                        headers=_h(app)).status_code == 403


def test_the_app_runs_the_team_page(client, monkeypatch):
    owner, member = _team_with_member(client)
    app = _app(client, owner, monkeypatch)
    mid = _uid(client, member)
    made = client.post("/v1/team/invites", json={"email": "kim@acme.com", "role": "member"}, headers=_h(app))
    assert made.status_code == 201, made.text
    team = client.get("/v1/team", headers=_h(app)).json()
    assert [i["email"] for i in team["invites"]] == ["kim@acme.com"]
    assert client.delete(f"/v1/team/invites/{team['invites'][0]['id']}", headers=_h(app)).status_code == 200
    assert client.patch(f"/v1/team/members/{mid}", json={"role": "admin"}, headers=_h(app)).json()["role"] == "admin"
    client.post("/v1/tables", json={"name": "leads"}, headers=_h(owner["session_token"]))
    ref = next(t["id"] for t in client.get("/v1/team/access", headers=_h(app)).json()["lists"])
    put = client.put(f"/v1/team/access/list/{ref}", json={"user_ids": [mid]}, headers=_h(app))
    assert put.status_code == 200, put.text
    assert client.delete(f"/v1/team/members/{mid}", headers=_h(app)).json()["removed"] is True


def test_leaving_from_the_app_hands_out_no_session(client, monkeypatch):
    _, member = _team_with_member(client)
    app = _app(client, member, monkeypatch)
    left = client.delete(f"/v1/team/members/{_uid(client, member)}", headers=_h(app))
    assert left.status_code == 200, left.text
    assert left.json()["signed_out"] is True and "session_token" not in left.json()
    assert client.get("/v1/auth/whoami", headers=_h(app)).status_code in (401, 403)


def test_the_app_makes_and_revokes_keys_and_sees_the_connected_apps(client, monkeypatch):
    owner, member = _team_with_member(client)
    app = _app(client, member, monkeypatch)
    key = client.post("/v1/api-keys", json={"name": "from the app", "environment": "test"}, headers=_h(app))
    assert key.status_code == 200 and key.json()["api_key"].startswith("rg_test_"), key.text
    listed = client.get("/v1/api-keys", headers=_h(app)).json()["items"]
    assert [(k["name"], k["created_by"]) for k in listed] == [("from the app", "sam@acme.com")]
    assert client.delete(f"/v1/api-keys/{key.json()['id']}", headers=_h(app)).json()["revoked"] is True
    apps = client.get("/v1/connected-apps", headers=_h(app)).json()["items"]
    assert [a.get("current") for a in apps] == [True]
    seen = client.get("/v1/connected-apps", headers=_h(owner["session_token"])).json()["items"]
    assert all("current" not in a for a in seen)


def test_the_app_keeps_webhooks_and_reads_the_sending_accounts(client, monkeypatch):
    owner, _ = _team_with_member(client)
    app = _app(client, owner, monkeypatch)
    hook = client.post("/v1/webhooks", json={"url": "https://example.com/hook", "events": ["email.received"]},
                       headers=_h(app))
    assert hook.status_code == 201 and hook.json()["webhook"]["secret"], hook.text
    wid = hook.json()["webhook"]["webhook_id"]
    assert [w["webhook_id"] for w in client.get("/v1/webhooks", headers=_h(app)).json()["items"]] == [wid]
    assert client.patch(f"/v1/webhooks/{wid}", json={"enabled": False}, headers=_h(app)).status_code == 200
    assert client.delete(f"/v1/webhooks/{wid}", headers=_h(app)).json() == {"deleted": wid}
    assert client.get("/v1/email/inboxes", headers=_h(app)).status_code == 200
    for network in ("linkedin", "instagram", "whatsapp", "gmail"):
        assert client.get(f"/v1/{network}/accounts", headers=_h(app)).status_code == 200


def test_passwords_and_switching_stay_with_the_dashboard(client, monkeypatch):
    owner, _ = _team_with_member(client)
    app = _app(client, owner, monkeypatch)
    assert client.post("/v1/auth/set-password", json={"password": "longenough12"}, headers=_h(app)).status_code == 403
    assert client.post("/v1/workspaces/switch", json={"organization_id": owner["organization"]["id"]},
                       headers=_h(app)).status_code == 403
    assert client.post("/v1/wallet/topups/x402", json={"amount": "10"}, headers=_h(app)).status_code == 403


def test_another_connected_app_gets_none_of_it(client):
    owner, member = _team_with_member(client)
    other = _connect(client, owner["session_token"]).json()["access_token"]
    for method, path, body in (("get", "/v1/plan", None), ("post", "/v1/plan", {"plan": "starter"}),
                               ("get", "/v1/wallet/invoices", None), ("get", "/v1/api-keys", None),
                               ("post", "/v1/api-keys", {"name": "x"}), ("get", "/v1/connected-apps", None),
                               ("post", "/v1/wallet/topups/checkout", {"amount": "10"}),
                               ("post", "/v1/wallet/auto-topup", {"enabled": True}),
                               ("post", "/v1/spend-guard", {"enabled": False}),
                               ("post", "/v1/team/invites", {"email": "kim@acme.com"}),
                               ("get", "/v1/webhooks", None), ("get", "/v1/linkedin/accounts", None),
                               ("post", "/v1/linkedin/accounts", {"name": "main"}),
                               ("get", "/v1/referrals", None)):
        r = getattr(client, method)(path, headers=_h(other), **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (path, r.text)
    assert client.delete(f"/v1/team/members/{_uid(client, member)}", headers=_h(other)).status_code == 403




