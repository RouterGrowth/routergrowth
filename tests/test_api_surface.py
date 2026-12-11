
import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")


def test_catalog_public(client):
    r = client.get("/v1/catalog/capabilities")
    assert r.status_code == 200
    slugs = [i["capability"] for i in r.json()["items"]]
    assert "contact.find" in slugs and "seo.serp" in slugs


def test_discover_never_charges_and_matches(client):
    r = client.post("/v1/discover", json={"query": "find and verify a work email"})
    assert r.status_code == 200
    assert any(i["capability"] == "contact.find" for i in r.json()["items"])


def test_auth_required(client):
    assert client.get("/v1/wallet").status_code == 401
    assert client.post("/v1/run", json={"capability": "contact.find", "input": {}}).status_code == 401


def test_invalid_input_rejected(signed_up):
    r = signed_up["client"].post("/v1/run", headers=signed_up["headers"],
                                 json={"capability": "contact.find", "input": {"first_name": "A"}})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_request"


def test_enum_values_are_checked_before_routing(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    r = c.post("/v1/run", headers=h, json={"capability": "company.jobs", "input": {"query": "growth engineer", "posted_within": "30d"}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    assert "posted_within must be one of 24h, week, month" in r.json()["error"]["message"]
    r = c.post("/v1/run", headers=h, json={"capability": "people.search", "input": {"titles": ["VP Marketing"], "seniority": ["vp", "head"]}})
    assert r.status_code == 400 and "'head'" in r.json()["error"]["message"]
    r = c.post("/v1/run", headers=h, json={"capability": "company.jobs", "input": {"query": "growth engineer", "posted_within": "Month"}})
    assert r.json().get("error", {}).get("code") != "invalid_request"


def test_unknown_search_fields_are_refused_before_routing(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    before = c.get("/v1/wallet", headers=h).json()["balance"]
    r = c.post("/v1/run", headers=h, json={"capability": "people.search",
                                           "input": {"titles": ["Consultant SEO"], "location": "Grenoble", "job_title": "x"}})
    err = r.json()["error"]
    assert r.status_code == 400 and err["code"] == "invalid_request"
    assert "location (did you mean locations?)" in err["message"] and "job_title (did you mean titles?)" in err["message"]
    assert err["details"]["suggested"] == {"location": "locations", "job_title": "titles"}
    r = c.post("/v1/run", headers=h, json={"capability": "company.search", "input": {"query": "plumbing", "locations": ["Lyon"]}})
    assert r.status_code == 400 and "locations (did you mean location?)" in r.json()["error"]["message"]
    assert c.get("/v1/wallet", headers=h).json()["balance"] == before


def test_unknown_capability(signed_up):
    r = signed_up["client"].post("/v1/run", headers=signed_up["headers"],
                                 json={"capability": "does.not.exist", "input": {}})
    assert r.json()["error"]["code"] == "capability_not_found"


def test_coming_soon_capability_not_executable(signed_up):
    r = signed_up["client"].post("/v1/run", headers=signed_up["headers"],
                                 json={"capability": "ads.spend_estimate", "input": {"domain": "b.co"}})
    assert r.json()["error"]["code"] == "provider_not_available"


def session_headers(client, email="dev@example.com"):
    code = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    token = client.post("/v1/auth/verify-code", json={"email": email, "code": code}).json()["session_token"]
    return {"Authorization": f"Bearer {token}"}


def test_key_lifecycle(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    denied = c.post("/v1/api-keys", json={"name": "ci key"}, headers=h)
    assert denied.status_code == 403 and "session" in denied.json()["error"]["message"]
    s = session_headers(c)
    r = c.post("/v1/api-keys", json={"name": "ci key"}, headers=s)
    raw = r.json()["api_key"]
    assert raw.startswith("rg_live_")
    assert c.get("/v1/wallet", headers={"Authorization": f"Bearer {raw}"}).status_code == 200
    assert any(k["name"] == "ci key" for k in c.get("/v1/api-keys", headers=h).json()["items"])
    c.delete(f"/v1/api-keys/{r.json()['id']}", headers=h)
    assert c.get("/v1/wallet", headers={"Authorization": f"Bearer {raw}"}).status_code == 401


def test_runs_visible_in_history(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    c.post("/v1/run", headers=h, json={"capability": "seo.serp", "input": {"keyword": "growth api"}})
    items = c.get("/v1/runs", headers=h).json()["items"]
    assert items and items[0]["capability"] == "seo.serp"
    detail = c.get(f"/v1/runs/{items[0]['run_id']}", headers=h).json()
    assert detail["result"]["simulated"] is True


def test_test_mode_topup(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    assert c.post("/v1/wallet/topups/checkout", json={"amount": "5"}, headers=h).status_code == 400
    r = c.post("/v1/wallet/topups/checkout", json={"amount": "20"}, headers=h)
    assert r.json()["mode"] == "test_simulation"
    assert c.get("/v1/wallet", headers=h).json()["balance"] == "21"














def test_planned_providers_listed_but_not_routable(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    cat = c.get("/v1/catalog/capabilities/contact.find").json()
    hunter = next(o for o in cat["offers"] if o["provider"] == "hunter")
    assert hunter["provider_status"] == "ready" and hunter["executable"] is False
    body = {"capability": "contact.find",
            "input": {"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"}}
    pinned = c.post("/v1/run", headers=h, json={**body, "routing": {"provider": "hunter"}}).json()
    assert pinned["status"] == "succeeded" and "hunter" not in [a["provider"] for a in pinned["attempts"]]
    auto = c.post("/v1/run", headers=h, json={**body, "routing": {"strategy": "cheapest"}}).json()
    assert auto["provider"] == "icypeas"
    new = c.get("/v1/catalog/capabilities/web.search").json()
    assert new["status"] == "live" and "exa" in new["providers"]
    exa = next(o for o in new["offers"] if o["provider"] == "exa")
    assert exa["provider_status"] == "ready" and exa["executable"] is False
    assert next(o for o in new["offers"] if o["provider"] == "apify")["executable"] is True
    search = c.post("/v1/run", headers=h, json={
        "capability": "web.search", "input": {"query": "agent data routers", "limit": 3},
        "routing": {"strategy": "cheapest"}}).json()
    assert search["provider"] == "dataforseo" and search["status"] == "succeeded"






def test_email_code_signin_flow(client):
    r = client.post("/v1/auth/request-code", json={"email": "flow@test.com"}).json()
    assert r["status"] == "sent" and len(r["dev_code"]) == 6
    bad = client.post("/v1/auth/verify-code",
                      json={"email": "flow@test.com", "code": "000000" if r["dev_code"] != "000000" else "111111"})
    assert bad.json()["error"]["code"] == "code_invalid"
    need = client.post("/v1/auth/verify-code", json={"email": "flow@test.com", "code": r["dev_code"]})
    assert need.json()["error"]["code"] == "org_name_required"
    assert client.get("/v1/auth/whoami").status_code == 401
    r2 = {"dev_code": r["dev_code"]}
    ok = client.post("/v1/auth/verify-code",
                     json={"email": "flow@test.com", "code": r2["dev_code"],
                           "organization_name": "Flow Co"}).json()
    assert ok["created"] is True
    spent = client.post("/v1/auth/verify-code",
                        json={"email": "flow@test.com", "code": r2["dev_code"]})
    assert spent.json()["error"]["code"] == "code_invalid"
    r2 = client.post("/v1/auth/request-code", json={"email": "flow2@test.com"}).json()
    ok = client.post("/v1/auth/verify-code",
                     json={"email": "flow2@test.com", "code": r2["dev_code"],
                           "organization_name": "Flow Co"}).json()
    assert ok["created"] is True and ok["session_token"].startswith("rg_sess_")
    assert ok["promotional_credit"]["amount"] == "1"
    h = {"Authorization": f"Bearer {ok['session_token']}"}
    assert client.get("/v1/wallet", headers=h).json()["balance"] == "1"
    assert client.get("/v1/api-keys", headers=h).json()["items"] == []
    me = client.get("/v1/auth/whoami", headers=h).json()
    assert me["auth_kind"] == "session" and "api_key" not in me
    r3 = client.post("/v1/auth/request-code", json={"email": "flow2@test.com"}).json()
    again = client.post("/v1/auth/verify-code",
                        json={"email": "flow2@test.com", "code": r3["dev_code"]}).json()
    assert again["created"] is False and again["organization"]["id"] == ok["organization"]["id"]
    assert client.delete("/v1/auth/session", headers=h).json()["signed_out"] is True
    assert client.get("/v1/wallet", headers=h).status_code == 401
    replay = client.post("/v1/auth/verify-code",
                         json={"email": "flow2@test.com", "code": r3["dev_code"]})
    assert replay.json()["error"]["code"] == "code_invalid"
    client.post("/v1/auth/request-code", json={"email": "flow3@test.com"})
    rl = client.post("/v1/auth/request-code", json={"email": "flow3@test.com"})
    assert rl.json()["error"]["code"] == "rate_limited"


def test_password_signin_flow(client):
    r = client.post("/v1/auth/request-code", json={"email": "pwd@test.com"}).json()
    ok = client.post("/v1/auth/verify-code",
                     json={"email": "pwd@test.com", "code": r["dev_code"],
                           "organization_name": "Pwd Co"}).json()
    h = {"Authorization": f"Bearer {ok['session_token']}"}
    assert client.get("/v1/auth/whoami", headers=h).json()["session"]["password_set"] is False
    nope = client.post("/v1/auth/sign-in", json={"email": "pwd@test.com", "password": "hunter22aa"})
    assert nope.status_code == 401
    assert client.post("/v1/auth/set-password", headers=h,
                       json={"password": "hunter22aa"}).json()["password_set"] is True
    assert client.get("/v1/auth/whoami", headers=h).json()["session"]["password_set"] is True
    good = client.post("/v1/auth/sign-in", json={"email": "pwd@test.com", "password": "hunter22aa"}).json()
    assert good["session_token"].startswith("rg_sess_")
    assert good["organization"]["id"] == ok["organization"]["id"]
    bad = client.post("/v1/auth/sign-in", json={"email": "pwd@test.com", "password": "wrong-pass"})
    assert bad.status_code == 401
    key = client.post("/v1/api-keys", json={"name": "k"}, headers=h).json()["api_key"]
    denied = client.post("/v1/auth/set-password", json={"password": "hijacked-pw"},
                         headers={"Authorization": f"Bearer {key}"})
    assert denied.status_code == 403


def test_dev_signup_is_closed_in_production(client, monkeypatch):
    from app.config import get_settings
    monkeypatch.setenv("APP_ENV", "production")
    get_settings.cache_clear()
    try:
        r = client.post("/v1/dev/signup", json={"email": "anyone@example.com",
                                                "organization_name": "Free Credit Inc"})
        assert r.status_code == 403, r.text
        assert r.json()["error"]["code"] == "forbidden"
    finally:
        get_settings.cache_clear()






def test_history_is_derived_from_the_run_log(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    person = {"first_name": "Alex", "last_name": "Rivera", "company_domain": "acme-corp.io"}
    c.post("/v1/run", headers=h, json={"capability": "contact.find", "input": person})
    c.post("/v1/run", headers=h, json={"capability": "contact.verify", "input": {"email": "alex.rivera@acme-corp.io"}})
    c.post("/v1/run", headers=h, json={"capability": "email.send",
                                       "input": {"inbox_id": "inbox_1", "to": ["Alex.Rivera@acme-corp.io"],
                                                 "subject": "hi", "text": "hello"}})
    c.post("/v1/run", headers=h, json={"capability": "seo.serp", "input": {"keyword": "unrelated"}})

    d = c.get("/v1/history", headers=h, params={"q": "alex.rivera@acme-corp.io"}).json()
    assert d["subject"] == {"query": "alex.rivera@acme-corp.io", "kind": "email",
                            "normalized": "alex.rivera@acme-corp.io"}
    assert d["by_capability"] == {"email.send": 1, "contact.verify": 1, "contact.find": 1}
    assert d["last_touch"]["channel"] == "email" and d["last_touch"]["status"] == "succeeded"
    assert [r["capability"] for r in d["reusable"]] == ["contact.verify"]
    find = next(i for i in d["items"] if i["capability"] == "contact.find")
    assert find["matched"] == [{"in": "result", "path": "email", "exact": True}]
    assert any("Already contacted" in x for x in d["hints"])

    d = c.get("/v1/history", headers=h, params={"q": "alex rivera"}).json()
    assert d["subject"]["kind"] == "text" and d["by_capability"] == {"contact.find": 1}
    assert d["items"][0]["matched"][0]["path"] == "first_name+last_name"

    d = c.get("/v1/history", headers=h, params={"q": "https://www.Acme-Corp.io/"}).json()
    assert d["subject"]["kind"] == "domain" and d["subject"]["normalized"] == "acme-corp.io"
    assert d["count"] == 3 and d["last_touch"]["capability"] == "email.send"
    assert d["reusable"] == []

    d = c.get("/v1/history", headers=h, params={"q": "nobody@nowhere.io"}).json()
    assert d["count"] == 0 and d["last_touch"] is None and d["hints"]

    assert c.get("/v1/history", headers=h, params={"q": "not an email", "kind": "email"}).json()["error"]["code"] == "invalid_request"
    assert c.get("/v1/history", headers=h, params={"q": "x", "kind": "nope"}).json()["error"]["code"] == "invalid_request"
    assert c.get("/v1/history", params={"q": "x"}).status_code == 401

    r = c.post("/v1/history", headers=h, json={"subjects": ["alex.rivera@acme-corp.io", "sam@example.org", "nope"], "kind": "email"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert (b["count"], b["seen"], b["unseen"], b["contacted"]) == (3, 1, 2, 1)
    assert b["items"][0]["contacted"] is True and b["items"][0]["reusable"][0]["capability"] == "contact.verify"
    assert b["items"][1]["seen"] is False
    assert "error" in b["items"][2]


def test_history_is_scoped_to_the_organization(client):
    a = client.post("/v1/dev/signup", json={"email": "a@acme-corp.io", "organization_name": "A"}).json()
    b = client.post("/v1/dev/signup", json={"email": "b@acme-corp.io", "organization_name": "B"}).json()
    ha, hb = {"Authorization": f"Bearer {a['api_key']}"}, {"Authorization": f"Bearer {b['api_key']}"}
    client.post("/v1/run", headers=ha, json={"capability": "contact.verify", "input": {"email": "shared@acme-corp.io"}})
    assert client.get("/v1/history", headers=ha, params={"q": "shared@acme-corp.io"}).json()["count"] == 1
    assert client.get("/v1/history", headers=hb, params={"q": "shared@acme-corp.io"}).json()["count"] == 0


def test_code_caps_count_guessed_out_codes(client):
    from datetime import timedelta
    from app.db import SessionLocal
    from app.models import AuthCode

    email = "flood@test.com"

    def age_codes(seconds):
        db = SessionLocal()
        for c in db.query(AuthCode).filter_by(email=email):
            c.created_at = c.created_at - timedelta(seconds=seconds)
        db.commit()
        db.close()

    for i in range(5):
        r = client.post("/v1/auth/request-code", json={"email": email})
        assert r.status_code == 200, (i, r.json())
        code = r.json()["dev_code"]
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            client.post("/v1/auth/verify-code", json={"email": email, "code": wrong})
        again = client.post("/v1/auth/request-code", json={"email": email})
        assert again.status_code == 429
        age_codes(61)
    sixth = client.post("/v1/auth/request-code", json={"email": email})
    assert sixth.status_code == 429 and "Too many" in sixth.json()["error"]["message"]
    assert client.post("/v1/auth/request-code", json={"email": "other@test.com"}).status_code == 200
    age_codes(3601)
    assert client.post("/v1/auth/request-code", json={"email": email}).status_code == 200
