
import pytest

TEAM_INBOX = "hello@routergrowth.com"
APP_CHARS = 80
USE_CHARS = 1000


def _session(client, email, org=None):
    code = client.post("/v1/auth/request-code", json={"email": email}).json()["dev_code"]
    body = {"email": email, "code": code}
    if org:
        body["organization_name"] = org
    r = client.post("/v1/auth/verify-code", json=body)
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['session_token']}"}


@pytest.fixture()
def outbox(client, monkeypatch):
    from app import emailer
    sent = []
    monkeypatch.setattr(emailer, "send_team_request",
                        lambda to, subject, text, reply_to=None: sent.append(
                            {"to": to, "subject": subject, "text": text, "reply_to": reply_to}))
    return sent


def test_a_request_is_mailed_to_the_team_with_the_person_as_reply_to(client, outbox):
    h = _session(client, "dana@acme.com", "Acme")
    r = client.post("/v1/apps/requests", headers=h,
                    json={"app": "  Pipedrive  ", "use": "Push the leads my agents find\ninto a pipeline.",
                          "url": "pipedrive.com"})
    assert r.status_code == 200, r.text
    assert r.json() == {"sent": True, "app": "Pipedrive"}
    assert len(outbox) == 1
    mail = outbox[0]
    from app import app_requests
    assert mail["to"] == TEAM_INBOX == app_requests.TEAM_INBOX
    assert (APP_CHARS, USE_CHARS) == (app_requests.APP_CHARS, app_requests.USE_CHARS)
    assert mail["reply_to"] == "dana@acme.com"
    assert mail["subject"] == "App request: Pipedrive (Acme)"
    assert "dana@acme.com asks for an app" in mail["text"]
    assert "App: Pipedrive\n" in mail["text"]
    assert "Its site, as they wrote it: pipedrive.com" in mail["text"]
    assert "> Push the leads my agents find\n> into a pipeline." in mail["text"]


def test_a_request_needs_the_name_of_an_app(client, outbox):
    h = _session(client, "dana@acme.com", "Acme")
    r = client.post("/v1/apps/requests", headers=h, json={"app": " ", "use": "anything"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    assert outbox == []


def test_a_request_is_bounded_and_kept_on_one_subject_line(client, outbox):
    h = _session(client, "dana@acme.com", "Acme")
    r = client.post("/v1/apps/requests", headers=h,
                    json={"app": "Sales\nforce " + "x" * 150, "use": "y" * 3000})
    assert r.status_code == 200, r.text
    mail = outbox[0]
    assert "\n" not in mail["subject"]
    assert len(r.json()["app"]) == APP_CHARS
    assert "y" * USE_CHARS in mail["text"] and "y" * (USE_CHARS + 1) not in mail["text"]


def test_a_request_with_nothing_written_still_goes(client, outbox):
    h = _session(client, "dana@acme.com", "Acme")
    assert client.post("/v1/apps/requests", headers=h, json={"app": "Notion"}).status_code == 200
    assert "> (nothing written)" in outbox[0]["text"]
    assert "Its site" not in outbox[0]["text"]


def test_the_app_itself_sends_the_request_for_the_person_signed_in_to_it(client, outbox, monkeypatch):
    from test_team import _connect, _h, _team_with_member
    _owner, member = _team_with_member(client)
    app = _connect(client, member["session_token"], first_party=True, monkeypatch=monkeypatch).json()["access_token"]
    r = client.post("/v1/apps/requests", headers=_h(app), json={"app": "Salesforce", "use": "Sync contacts."})
    assert r.status_code == 200, r.text
    assert outbox[0]["reply_to"] and outbox[0]["reply_to"] in outbox[0]["text"]
    assert outbox[0]["subject"].startswith("App request: Salesforce (")


def test_another_connected_app_cannot_request_an_app(client, outbox, monkeypatch):
    from test_team import _connect, _h, _team_with_member
    owner, _member = _team_with_member(client)
    other = _connect(client, owner["session_token"], first_party=False, monkeypatch=monkeypatch).json()["access_token"]
    r = client.post("/v1/apps/requests", headers=_h(other), json={"app": "Salesforce"})
    assert r.status_code == 403, r.text
    assert outbox == []


def test_an_api_key_cannot_request_an_app(client, outbox):
    h = _session(client, "dana@acme.com", "Acme")
    key = client.post("/v1/api-keys", headers=h, json={"name": "agent"}).json()["api_key"]
    r = client.post("/v1/apps/requests", headers={"Authorization": f"Bearer {key}"}, json={"app": "Pipedrive"})
    assert r.status_code == 403, r.text
    assert outbox == []


def test_the_person_is_told_when_the_email_did_not_leave(client):
    h = _session(client, "dana@acme.com", "Acme")
    r = client.post("/v1/apps/requests", headers=h, json={"app": "Pipedrive"})
    assert r.status_code >= 400 and r.json()["error"]["code"] == "email_not_configured"
