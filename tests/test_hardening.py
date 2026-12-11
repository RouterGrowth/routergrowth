
import dataclasses
import importlib
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from conftest import CLAUDE_REDIRECT, run_oauth_flow

RUN_INPUT = {"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"}


def _run(signed_up, headers=None, **extra):
    c, h = signed_up["client"], signed_up["headers"]
    body = {"capability": "contact.find", "input": RUN_INPUT, "routing": {"provider": "auto"}, **extra}
    return c.post("/v1/run", json=body, headers={**h, **(headers or {})})


def _mod(name: str):
    return importlib.import_module(name)





def test_raw_query_params_cannot_override_the_platform_credential(client, monkeypatch):
    endpoint = _mod("app.adapters.endpoint")
    models = _mod("app.models")
    settings = _mod("app.config").get_settings()
    monkeypatch.setattr(settings, "hunter_api_key", "platform-key")
    captured = {}

    class R:
        status_code, content, text = 200, b"{}", "{}"

        def json(self):
            return {}

    def fake_send(method, url, **kw):
        captured.update(method=method, url=url, **kw)
        return R()

    monkeypatch.setattr(endpoint, "send", fake_send)
    row = models.ProviderEndpoint(provider="hunter", endpoint="/domain-search", method="GET")
    adapter = endpoint.EndpointAdapter(row, hold_micro=10_000)
    adapter._http({"body": {"domain": "acme.com", "api_key": "from-body"},
                   "query": {"api_key": "from-query"}, "path": {}})
    assert captured["url"] == "https://api.hunter.io/v2/domain-search"
    assert captured["params"]["api_key"] == "platform-key"
    assert captured["params"]["domain"] == "acme.com"



def test_a_booting_process_leaves_a_siblings_live_run_alone(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    models, billing, worker = _mod("app.models"), _mod("app.billing"), _mod("app.worker")
    db = _mod("app.db").SessionLocal()
    try:
        run_id = _run(signed_up).json()["run_id"]
        run = db.get(models.ApiRun, run_id)
        wallet = billing.get_or_create_wallet(db, run.organization_id)
        hold = billing.reserve(db, wallet.id, run.id, 400_000)
        run.status = "running"
        db.commit()
        out = worker.recover_on_startup(recheck=False)
        assert out["failed"] == 0 and out["holds_released"] == 0
        billing.settle(db, hold.id, 300_000)
    finally:
        db.close()
    assert c.get("/v1/wallet", headers=h).json()["reserved"] == "0"


def test_recovery_releases_holds_of_interrupted_runs(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    models, billing, worker = _mod("app.models"), _mod("app.billing"), _mod("app.worker")
    db = _mod("app.db").SessionLocal()
    try:
        run_id = _run(signed_up).json()["run_id"]
        run = db.get(models.ApiRun, run_id)
        wallet = billing.get_or_create_wallet(db, run.organization_id)
        billing.reserve(db, wallet.id, run.id, 400_000)
        run.status = "running"
        db.commit()
        assert c.get("/v1/wallet", headers=h).json()["reserved"] == "0.4"
    finally:
        db.close()
    out = worker.recover_on_startup(min_age_s=0)
    assert out["failed"] == 1 and out["holds_released"] == 1
    w = c.get("/v1/wallet", headers=h).json()
    assert w["reserved"] == "0" and w["available"] == w["balance"]
    d = c.get(f"/v1/runs/{run_id}", headers=h).json()
    assert d["status"] == "failed" and d["error"]["code"] == "interrupted"


def test_worker_crash_after_reserve_releases_the_hold(signed_up, monkeypatch):
    c, h = signed_up["client"], signed_up["headers"]
    executor, billing = _mod("app.executor"), _mod("app.billing")

    def boom(db, run):
        wallet = billing.get_or_create_wallet(db, run.organization_id)
        billing.reserve(db, wallet.id, run.id, 250_000)
        raise RuntimeError("adapter exploded between reserve and settle")

    monkeypatch.setattr(executor, "run_existing", boom)
    r = _run(signed_up)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "failed" and body["error"]["code"] == "internal_error"
    w = c.get("/v1/wallet", headers=h).json()
    assert w["reserved"] == "0" and w["balance"] == "1"



def test_idempotency_conflict_returns_the_winner_and_withdraws_the_loser(signed_up, monkeypatch):
    c, h = signed_up["client"], signed_up["headers"]
    v1, models = _mod("app.api.v1"), _mod("app.models")
    winner = _run(signed_up).json()
    real_create = v1.create_run

    def racing_create(db, **kw):
        run = real_create(db, **kw)
        db.add(models.IdempotencyRecord(organization_id=kw["organization_id"], endpoint="/v1/run",
                                        idempotency_key="race-1", run_id=winner["run_id"]))
        db.commit()
        return run

    monkeypatch.setattr(v1, "create_run", racing_create)
    r = _run(signed_up, headers={"Idempotency-Key": "race-1"})
    assert r.status_code == 200, r.text
    assert r.headers["Idempotent-Replay"] == "true" and r.json()["run_id"] == winner["run_id"]
    losers = c.get("/v1/runs?status=cancelled", headers=h).json()["items"]
    assert len(losers) == 1 and losers[0]["error"]["code"] == "duplicate_request"
    assert c.get("/v1/wallet", headers=h).json()["reserved"] == "0"
    again = _run(signed_up, headers={"Idempotency-Key": "race-1"})
    assert again.headers["Idempotent-Replay"] == "true" and again.json()["run_id"] == winner["run_id"]



def test_token_bucket_refuses_then_refills():
    ratelimit = _mod("app.ratelimit")
    lim = ratelimit.Limiter()
    limits = ((3, 60.0),)
    assert [lim.allow("t", "ip", limits, now=0.0) for _ in range(3)] == [None, None, None]
    retry = lim.allow("t", "ip", limits, now=0.0)
    assert retry is not None and 0 < retry <= 20
    assert lim.allow("t", "other-ip", limits, now=0.0) is None
    assert lim.allow("t", "ip", limits, now=21.0) is None
    assert lim.allow("t", "ip", limits, now=21.0) is not None
    assert ratelimit.match("POST", "/v1/auth/sign-in").name == "password-signin"
    assert ratelimit.match("GET", "/v1/catalog/capabilities").name == "catalog"
    assert ratelimit.match("GET", "/v1/wallet").name == "api"
    assert ratelimit.match("GET", "/healthz") is None


@pytest.fixture()
def limited(tmp_path):
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path}/test.db"
    os.environ["RATE_LIMITS_ENABLED"] = "1"
    os.environ["SIGNUPS_PER_IP_PER_DAY"] = "1"
    for mod in list(sys.modules):
        if mod.startswith("app"):
            del sys.modules[mod]
    try:
        from app.main import app
        with TestClient(app) as c:
            yield c
    finally:
        os.environ["RATE_LIMITS_ENABLED"] = "0"
        os.environ.pop("SIGNUPS_PER_IP_PER_DAY", None)


def test_sign_in_is_rate_limited_per_client(limited):
    body = {"email": "nobody@test.com", "password": "wrong-password"}
    codes = [limited.post("/v1/auth/sign-in", json=body).status_code for _ in range(10)]
    assert codes == [401] * 10
    r = limited.post("/v1/auth/sign-in", json=body, headers={"Origin": "http://localhost:8899"})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    assert r.json()["error"]["request_id"] == r.headers["X-Request-Id"]
    assert int(r.headers["Retry-After"]) >= 1
    assert r.headers["access-control-allow-origin"] == "http://localhost:8899"
    assert limited.get("/healthz").status_code == 200
    assert limited.post("/v1/discover", json={"query": "tiktok comments"}).status_code == 200


def test_mcp_is_limited_per_credential_with_an_ip_backstop(limited, monkeypatch):
    ratelimit = _mod("app.ratelimit")
    small = tuple(ratelimit.Rule("mcp", ("POST",), "/mcp", ((2, 60),), per_credential=True,
                                 ip_backstop=((3, 60),)) if r.name == "mcp" else r
                  for r in ratelimit.RULES)
    monkeypatch.setattr(ratelimit, "RULES", small)
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    def call(key):
        return limited.post("/mcp", json=msg, headers={"Authorization": f"Bearer {key}"}).status_code

    assert [call("rg_live_a"), call("rg_live_a"), call("rg_live_a")] == [401, 401, 429]
    assert call("rg_live_b") == 401
    assert call("rg_live_c") == 429
    assert ratelimit.match("POST", "/mcp/k/rg_live_x").name == "mcp"


PLATFORM_IP, OTHER_IP = "203.0.113.7", "198.51.100.9"


def _shrunk(ratelimit, name, limits, ip_backstop):
    return tuple(dataclasses.replace(r, limits=limits, ip_backstop=ip_backstop) if r.name == name else r
                 for r in ratelimit.RULES)


def test_rest_is_limited_per_credential_with_an_ip_backstop(limited, monkeypatch):
    ratelimit = _mod("app.ratelimit")
    code = limited.post("/v1/auth/request-code", json={"email": "agent@test.com"}).json()["dev_code"]
    session = limited.post("/v1/auth/verify-code", json={
        "email": "agent@test.com", "code": code, "organization_name": "Agent"}).json()["session_token"]
    monkeypatch.setattr(ratelimit, "RULES", _shrunk(ratelimit, "api", ((2, 60),), ((4, 60),)))

    def wallet(key=None, ip=PLATFORM_IP):
        headers = {"Fly-Client-IP": ip}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return limited.get("/v1/wallet", headers=headers).status_code

    assert [wallet("rg_live_busy") for _ in range(3)] == [401, 401, 429]
    assert wallet(session) == 200
    assert wallet("rg_live_other") == 401
    assert wallet("rg_live_more") == 429
    assert wallet("rg_live_more", ip=OTHER_IP) == 401
    assert [wallet(), wallet(), wallet()] == [401, 401, 429]


@pytest.mark.parametrize("name, method, path, body, status", [
    ("discover", "POST", "/v1/discover", {"query": "tiktok comments"}, 200),
    ("catalog", "GET", "/v1/catalog/capabilities", None, 200),
    ("inspect", "POST", "/v1/inspect", {"capability": "contact.find"}, 401),
])
def test_catalog_routes_key_a_bearer_per_credential_and_the_rest_per_ip(
        limited, monkeypatch, name, method, path, body, status):
    ratelimit = _mod("app.ratelimit")
    monkeypatch.setattr(ratelimit, "RULES", _shrunk(ratelimit, name, ((1, 60),), ((2, 60),)))

    def call(key=None):
        headers = {"Fly-Client-IP": PLATFORM_IP}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return limited.request(method, path, json=body, headers=headers).status_code

    assert [call(), call()] == [status, 429]
    assert [call("rg_live_a"), call("rg_live_a")] == [status, 429]
    assert call("rg_live_b") == status
    assert call("rg_live_c") == 429


def test_sign_in_codes_oauth_and_lead_finder_stay_per_ip_with_a_bearer(limited):
    ratelimit = _mod("app.ratelimit")
    for method, path in (("POST", "/v1/auth/sign-in"), ("POST", "/v1/auth/request-code"),
                         ("POST", "/v1/auth/verify-code"), ("POST", "/v1/auth/password/request-link"),
                         ("POST", "/v1/auth/password/signup"), ("POST", "/v1/auth/password/complete"),
                         ("POST", "/v1/auth/set-password"), ("GET", "/v1/auth/social/google/start"),
                         ("POST", "/v1/auth/verify-email/send"), ("POST", "/v1/auth/verify-email/confirm"),
                         ("GET", "/v1/auth/whoami"), ("POST", "/oauth/register"), ("POST", "/oauth/token"),
                         ("POST", "/oauth/consent"), ("POST", "/v1/tools/lead-finder/requests"),
                         ("POST", "/v1/tools/lead-finder/confirm"), ("POST", "/v1/tools/lead-finder/status")):
        assert not ratelimit.match(method, path).per_credential, path
    body = {"email": "nobody@test.com", "password": "wrong-password"}
    codes = [limited.post("/v1/auth/sign-in", json=body,
                          headers={"Authorization": f"Bearer rg_live_{i}"}).status_code for i in range(11)]
    assert codes == [401] * 10 + [429]




def test_oauth_registration_fits_a_shared_platform_ip(limited):
    body = {"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "client_name": "Claude"}
    codes = [limited.post("/oauth/register", json=body).status_code for _ in range(20)]
    assert codes == [201] * 20
    assert limited.post("/oauth/register", json=body).status_code == 429


def test_new_workspaces_per_ip_are_capped(limited):
    def create(email, org):
        code = limited.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
        return limited.post("/v1/auth/verify-code",
                            json={"email": email, "code": code, "organization_name": org})

    first = create("one@test.com", "One")
    assert first.status_code == 200 and first.json()["created"] is True
    second = create("two@test.com", "Two")
    assert second.status_code == 429 and second.json()["error"]["code"] == "rate_limited"
    v1, models = _mod("app.api.v1"), _mod("app.models")
    db = _mod("app.db").SessionLocal()
    try:
        db.add(models.AuthCode(email="one@test.com", code_hash=v1._code_hash("one@test.com", "313131"),
                               expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
        db.commit()
    finally:
        db.close()
    again = limited.post("/v1/auth/verify-code", json={"email": "one@test.com", "code": "313131"})
    assert again.status_code == 200 and again.json()["created"] is False




def test_throwaway_inboxes_cannot_sign_up_on_any_path(client):
    User = _mod("app.models").User
    email = "rgown1-68097f@reusable.email"

    def refused(r):
        return r.status_code == 400 and r.json()["error"]["code"] == "disposable_email"

    assert refused(client.post("/v1/auth/request-code", json={"email": email}))
    assert refused(client.post("/v1/auth/password/signup", json={"email": email, "password": "correct horse 1"}))
    assert refused(client.post("/v1/auth/password/request-link", json={"email": email, "purpose": "signup"}))
    db = _mod("app.db").SessionLocal()
    try:
        assert db.query(User).filter_by(email=email).first() is None
        db.add(User(email="old@mailinator.com"))
        db.commit()
    finally:
        db.close()
    r = client.post("/v1/auth/request-code", json={"email": "old@mailinator.com"})
    assert r.status_code == 200 and "dev_code" in r.json()


def test_sign_up_is_refused_by_where_the_mail_goes(client, monkeypatch):
    abuse = _mod("app.abuse")
    monkeypatch.setattr(_mod("app.config").get_settings(), "signup_mail_check", True)
    answers = {"fetisimo.com": ("mx.reusable.email",), "aolian666.com": (), "acme-robotics.com": ("aspmx.l.google.com",),
               "slow-dns.com": None}
    asked = []

    def fake(domain):
        asked.append(domain)
        return answers[domain]

    monkeypatch.setattr(abuse, "mail_hosts", fake)

    def signup(email):
        return client.post("/v1/auth/password/signup", json={"email": email, "password": "correct horse 1"})

    for email in ("rgd286-43114015db718314@fetisimo.com", "rgd114-83323aa056df472b@aolian666.com"):
        r = signup(email)
        assert r.status_code == 400 and r.json()["error"]["code"] == "disposable_email", email
        assert client.post("/v1/auth/request-code", json={"email": email}).status_code == 400
    assert "can't receive mail" in signup("x@aolian666.com").json()["error"]["message"]
    assert signup("ana@acme-robotics.com").status_code == 200
    assert signup("bo@slow-dns.com").status_code == 200
    for email in ("rgd431-4ca639c459b48519@gmail.com", "RGown1-2f03bed03b6f4171@acme-robotics.com"):
        r = signup(email)
        assert r.status_code == 400 and r.json()["error"]["code"] == "disposable_email", email
    assert not any(abuse.is_scripted(e) for e in ("rg@acme.com", "rgarcia-2024@acme.com", "rgd431@acme.com",
                                                  "rg.dupont-4ca639c459b48519@acme.com", "margot1-4ca639c4@acme.com"))
    asked.clear()
    assert signup("someone.new@gmail.com").status_code == 200
    assert client.post("/v1/auth/request-code", json={"email": "quiet.otter43@passmail.com"}).status_code == 200
    assert asked == []





def test_every_live_code_for_an_address_is_accepted(client):
    v1, models = _mod("app.api.v1"), _mod("app.models")
    email = "two-codes@test.com"
    first = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    db = _mod("app.db").SessionLocal()
    try:
        db.add(models.AuthCode(email=email, code_hash=v1._code_hash(email, "424242"),
                               expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
        db.commit()
    finally:
        db.close()
    wrong = client.post("/v1/auth/verify-code", json={"email": email, "code": "000000"})
    assert wrong.json()["error"]["code"] == "code_invalid"
    ok = client.post("/v1/auth/verify-code",
                     json={"email": email, "code": first, "organization_name": "Two Codes"})
    assert ok.status_code == 200 and ok.json()["created"] is True
    replay = client.post("/v1/auth/verify-code", json={"email": email, "code": "424242"})
    assert replay.json()["error"]["code"] == "code_invalid"


def test_password_sign_in_does_the_same_work_for_unknown_accounts(client):
    v1 = _mod("app.api.v1")
    assert v1._dummy_password_hash is None
    r = client.post("/v1/auth/sign-in", json={"email": "ghost@test.com", "password": "whatever1"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_credentials"
    assert v1._dummy_password_hash is not None and v1._dummy_password_hash.startswith("scrypt$")



def test_refresh_replay_after_the_grace_window_revokes_the_family(signed_up):
    client = signed_up["client"]
    oauth, models = _mod("app.oauth"), _mod("app.models")
    flow = run_oauth_flow(client)
    refreshed = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": flow["refresh_token"], "client_id": flow["client_id"]}).json()
    fresh = {"Authorization": f"Bearer {refreshed['access_token']}"}
    assert client.get("/v1/wallet", headers=fresh).status_code == 200

    db = _mod("app.db").SessionLocal()
    try:
        old = db.query(models.OAuthToken).filter_by(access_token_hash=oauth.hash_api_key(flow["access_token"])).one()
        assert old.family_id and old.family_id.startswith("fam_")
        old.revoked_at = datetime.now(timezone.utc) - oauth.REFRESH_REUSE_GRACE - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    replay = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": flow["refresh_token"], "client_id": flow["client_id"]})
    assert replay.status_code == 400 and replay.json()["error"] == "invalid_grant"
    assert "reused" in replay.json()["error_description"]
    assert client.get("/v1/wallet", headers=fresh).status_code == 401
    again = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": refreshed["refresh_token"], "client_id": flow["client_id"]})
    assert again.status_code == 400


def test_connector_tokens_cannot_touch_account_settings(signed_up):
    client = signed_up["client"]
    flow = run_oauth_flow(client)
    h = {"Authorization": f"Bearer {flow['access_token']}"}
    assert client.get("/v1/wallet", headers=h).status_code == 200
    assert client.get("/v1/runs", headers=h).status_code == 200
    assert client.get("/v1/auth/whoami", headers=h).json()["auth_kind"] == "oauth"
    assert client.post("/v1/inspect", json={"capability": "contact.find"}, headers=h).status_code == 200
    run = client.post("/v1/run", json={"capability": "contact.find", "input": RUN_INPUT}, headers=h)
    assert run.status_code == 200 and client.get(f"/v1/runs/{run.json()['run_id']}", headers=h).status_code == 200
    for method, path, body in (
        ("POST", "/v1/api-keys", {"name": "persist", "environment": "live"}),
        ("GET", "/v1/api-keys", None),
        ("POST", "/v1/wallet/auto-topup", {"enabled": True}),
        ("POST", "/v1/wallet/topups/checkout", {"amount": "20"}),
        ("POST", "/v1/spend-guard", {"enabled": False}),
        ("POST", "/v1/auth/set-password", {"password": "hunter2hunter2"}),
        ("GET", "/v1/connected-apps", None),
        ("DELETE", "/v1/auth/session", None),
    ):
        r = client.request(method, path, json=body, headers=h)
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden", (method, path, r.text)
    keys = client.get("/v1/api-keys", headers={"Authorization": f"Bearer {flow['session_token']}"}).json()["items"]
    assert "persist" not in {k["name"] for k in keys}
    mcp = client.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                               "params": {"name": "balance", "arguments": {}}})
    assert mcp.status_code == 200 and "balance" in mcp.json()["result"]["content"][0]["text"]


def test_consent_page_names_the_redirect_destination(client):
    from conftest import pkce_pair
    _, challenge = pkce_pair()
    reg = client.post("/oauth/register", json={"redirect_uris": [CLAUDE_REDIRECT], "client_name": "Claude"}).json()
    page = client.get("/oauth/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CLAUDE_REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})
    assert page.status_code == 200 and "sent to <b>claude.ai</b>" in page.text
    assert page.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]


def test_connected_apps_lists_the_grant(signed_up):
    client = signed_up["client"]
    flow = run_oauth_flow(client)
    apps = client.get("/v1/connected-apps", headers={"Authorization": f"Bearer {flow['session_token']}"}).json()
    assert [a["name"] for a in apps["items"]] == ["Claude"]



def test_validation_errors_use_the_envelope(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", json={"capability": "contact.find", "input": RUN_INPUT, "wait_seconds": 999}, headers=h)
    assert r.status_code == 400
    body = r.json()["error"]
    assert body["code"] == "invalid_request" and body["details"]["errors"][0]["field"] == "wait_seconds"
    assert body["request_id"] == r.headers["X-Request-Id"]
    bad_json = c.post("/v1/run", content="{not json", headers={**h, "content-type": "application/json"})
    assert bad_json.status_code == 400 and bad_json.json()["error"]["code"] == "invalid_request"




def test_oversized_bodies_are_refused_before_parsing(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    settings = _mod("app.config").get_settings()
    big = '{"capability": "contact.find", "input": {"note": "' + "x" * (settings.max_run_body_bytes + 10) + '"}}'
    r = c.post("/v1/run", content=big, headers={**h, "content-type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"
    mid = '{"capability": "contact.find", "input": {"note": "' + "x" * (settings.max_request_body_bytes + 10) + '"}}'
    assert c.post("/v1/run", content=mid, headers={**h, "content-type": "application/json"}).status_code != 413
    r = c.post("/v1/inspect", content=mid, headers={**h, "content-type": "application/json"})
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"





def test_production_refuses_placeholder_secrets(client):
    config = _mod("app.config")
    bad = config.Settings(app_env="production", database_url="sqlite:///x.db")
    problems = bad.production_problems()
    assert any("API_KEY_HASH_SECRET" in p for p in problems)
    assert any("DATABASE_URL" in p for p in problems)
    good = config.Settings(app_env="production", database_url="postgresql://u:p@h/db",
                           api_key_hash_secret="a" * 64)
    assert good.production_problems() == []
    assert config.Settings(app_env="development").production_problems() == []




