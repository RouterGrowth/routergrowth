from test_team import _connect, _h, _sign_up

ANSWERS = {"role": "founder", "team_size": "2-20", "use_case": ["leads"], "heard_from": "x"}


def _app(client, who, monkeypatch):
    return _connect(client, who["session_token"], first_party=True, monkeypatch=monkeypatch).json()["access_token"]


def test_the_app_saves_the_answers_of_the_person_signed_in_to_it(client, monkeypatch):
    maya = _sign_up(client, "maya@acme.com")
    app = _app(client, maya, monkeypatch)
    saved = client.post("/v1/auth/profile", json={**ANSWERS, "company_website": "acme.com"}, headers=_h(app))
    assert saved.status_code == 200, saved.text
    assert saved.json()["profile"]["role"] == "founder" and saved.json()["profile"]["use_case"] == "leads"
    me = client.get("/v1/auth/whoami", headers=_h(maya["session_token"])).json()
    assert me["session"]["profile"]["heard_from"] == "x" and me["session"]["profile"]["team_size"] == "2-20"
    bad = client.post("/v1/auth/profile", json={**ANSWERS, "role": "wizard"}, headers=_h(app))
    assert bad.status_code == 400, bad.text


def test_any_other_connected_app_cannot_write_the_answers(client):
    maya = _sign_up(client, "maya@acme.com")
    other = _connect(client, maya["session_token"]).json()["access_token"]
    refused = client.post("/v1/auth/profile", json=ANSWERS, headers=_h(other))
    assert refused.status_code == 403, refused.text
    key = client.post("/v1/api-keys", json={"name": "k", "environment": "test"},
                      headers=_h(maya["session_token"])).json()["api_key"]
    assert client.post("/v1/auth/profile", json=ANSWERS, headers=_h(key)).status_code == 403


def test_whoami_says_whom_the_app_asks(client, monkeypatch):
    from app.config import get_settings
    ours = _sign_up(client, "tester@routergrowth.com", org="Ours")
    theirs = _sign_up(client, "maya@acme.com")
    asked = lambda who: client.get("/v1/auth/whoami", headers=_h(who["session_token"])).json()["session"]["app_onboarding"]
    assert asked(ours) is True and asked(theirs) is True
    monkeypatch.setattr(get_settings(), "app_onboarding_domains", "routergrowth.com")
    assert asked(ours) is True and asked(theirs) is False
    monkeypatch.setattr(get_settings(), "app_onboarding_domains", " @Acme.com ")
    assert asked(ours) is False and asked(theirs) is True
    monkeypatch.setattr(get_settings(), "app_onboarding_domains", "*")
    assert asked(ours) is True and asked(theirs) is True
    monkeypatch.setattr(get_settings(), "app_onboarding_domains", "")
    assert asked(ours) is False and asked(theirs) is False


