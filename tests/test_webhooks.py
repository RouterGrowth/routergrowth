
import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_mcp import payload_of, tool

AGENTMAIL_SECRET = "whsec_" + base64.b64encode(b"agentmail-signing-key").decode()


def _db():
    from app.db import SessionLocal
    return SessionLocal()


@pytest.fixture()
def wired(signed_up, monkeypatch):
    from app import webhooks
    from app.models import OrganizationResource, ProviderWebhook

    db = _db()
    org = signed_up["org"]
    db.add_all([
        OrganizationResource(organization_id=org, provider="agentmail", kind="inbox",
                             name="hello@acme.dev", external_id="hello@acme.dev"),
        OrganizationResource(organization_id=org, provider="unipile", kind="linkedin_account",
                             name="main", external_id="acc_li_1"),
        OrganizationResource(organization_id=org, provider="unipile", kind="gmail_account",
                             name="work", external_id="acc_gm_1"),
        ProviderWebhook(provider="agentmail", source="events", external_id="wh_1",
                        url="https://api.example.com/v1/inbound/agentmail", secret=AGENTMAIL_SECRET),
    ])
    db.commit(); db.close()
    sent, answers = [], []

    def fake_send(url, body, headers):
        sent.append({"url": url, "body": body, "headers": headers})
        return answers.pop(0) if answers else 200

    monkeypatch.setattr(webhooks, "send", fake_send)
    monkeypatch.setattr(webhooks, "_submit", lambda fn, *args: fn(*args))
    return {**signed_up, "sent": sent, "answers": answers}


def agentmail_post(client, body: dict, secret: str = AGENTMAIL_SECRET, msg_id: str = "msg_1", stamp: int | None = None):
    raw = json.dumps(body).encode()
    stamp = str(stamp or int(time.time()))
    key = base64.b64decode(secret.removeprefix("whsec_"))
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{stamp}.".encode() + raw, hashlib.sha256).digest()).decode()
    return client.post("/v1/inbound/agentmail", content=raw,
                       headers={"svix-id": msg_id, "svix-timestamp": stamp, "svix-signature": f"v1,{sig}",
                                "Content-Type": "application/json"})


def unipile_post(client, body: dict, auth: str | None = None):
    from app import events
    return client.post("/v1/inbound/unipile", json=body, headers={"Unipile-Auth": auth or events.unipile_auth()})


RECEIVED = {"type": "event", "event_type": "message.received", "event_id": "evt_am_1",
            "message": {"inbox_id": "hello@acme.dev", "thread_id": "thd_1", "message_id": "<m1@mail>",
                        "labels": ["received"], "timestamp": "2026-10-03T10:00:00Z",
                        "from": "Jane Doe <jane@example.com>", "to": ["hello@acme.dev"],
                        "subject": "Re: quick question", "preview": "Sure, Tuesday works", "text": "Sure, Tuesday works for me."}}
LI_MESSAGE = {"account_id": "acc_li_1", "account_type": "LINKEDIN", "account_info": {"user_id": "ME"},
              "event": "message_received", "chat_id": "chat_1", "timestamp": "2026-10-03T10:05:00Z",
              "message_id": "msg_li_1", "message": "Happy to chat",
              "sender": {"attendee_id": "a1", "attendee_name": "Sam Lee", "attendee_provider_id": "THEM",
                         "attendee_profile_url": "https://www.linkedin.com/in/samlee/"}}


def test_endpoint_lifecycle_and_validation(wired):
    c, h = wired["client"], wired["headers"]
    r = c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/rg", "events": ["email.received"],
                                     "description": "replies"}, headers=h)
    assert r.status_code == 201, r.text
    hook = r.json()["webhook"]
    assert hook["secret"].startswith("whsec_") and hook["events"] == ["email.received"] and hook["enabled"]

    listed = c.get("/v1/webhooks", headers=h).json()
    assert [i["webhook_id"] for i in listed["items"]] == [hook["webhook_id"]] and "secret" not in listed["items"][0]
    assert {"email.received", "linkedin.message_received"} <= {t["type"] for t in listed["event_types"]}

    assert c.post("/v1/webhooks", json={"url": "ftp://x.dev/a"}, headers=h).status_code == 400
    assert c.post("/v1/webhooks", json={"url": "https://user:pw@x.dev/a"}, headers=h).status_code == 400
    bad = c.post("/v1/webhooks", json={"url": "https://x.dev/a", "events": ["email.opened"]}, headers=h)
    assert bad.status_code == 400 and "email.opened" in bad.json()["error"]["message"]

    r = c.patch(f"/v1/webhooks/{hook['webhook_id']}", json={"events": [], "enabled": False}, headers=h)
    assert r.json()["webhook"]["events"] == [] and r.json()["webhook"]["enabled"] is False
    assert c.patch(f"/v1/webhooks/{hook['webhook_id']}", json={"enabled": True}, headers=h).json()["webhook"]["disabled_reason"] == ""

    tested = c.post(f"/v1/webhooks/{hook['webhook_id']}/test", headers=h).json()
    assert tested["delivered"] and tested["status_code"] == 200 and tested["event"]["type"] == "webhook.test"

    for _ in range(4):
        assert c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/more"}, headers=h).status_code == 201
    assert c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/six"}, headers=h).status_code == 409

    assert c.delete(f"/v1/webhooks/{hook['webhook_id']}", headers=h).json() == {"deleted": hook["webhook_id"]}
    assert c.get(f"/v1/webhooks/{hook['webhook_id']}", headers=h).status_code == 404
    assert c.get("/v1/webhooks").status_code == 401


def test_production_urls_must_be_public_https(monkeypatch):
    from app import webhooks
    from app.errors import ApiError

    monkeypatch.setattr(webhooks, "_resolve", lambda host: {"ok.dev": ["93.184.216.34"], "in.dev": ["10.0.0.5"],
                                                            "meta.dev": ["169.254.169.254"]}[host])
    assert webhooks.check_url("https://ok.dev/hook", strict=True) == "https://ok.dev/hook"
    for url in ("http://ok.dev/hook", "https://in.dev/hook", "https://meta.dev/latest", "https://api.routergrowth.com/v1/run"):
        with pytest.raises(ApiError):
            webhooks.check_url(url, strict=True)


def test_agentmail_reply_becomes_one_event_and_one_signed_delivery(wired):
    c, h, sent = wired["client"], wired["headers"], wired["sent"]
    hook = c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/rg"}, headers=h).json()["webhook"]

    r = agentmail_post(c, RECEIVED)
    assert r.status_code == 200 and r.json() == {"received": True, "recorded": True}

    assert len(sent) == 1 and sent[0]["url"] == "https://hooks.acme.dev/rg"
    body = json.loads(sent[0]["body"])
    assert body["type"] == "email.received" and body["id"].startswith("evt_")
    assert body["data"] == {"inbox": "hello@acme.dev", "inbox_id": "hello@acme.dev", "message_id": "<m1@mail>",
                            "thread_id": "thd_1", "from": "Jane Doe <jane@example.com>", "to": ["hello@acme.dev"],
                            "cc": [], "subject": "Re: quick question", "preview": "Sure, Tuesday works",
                            "text": "Sure, Tuesday works for me.", "text_from_html": False, "links": [],
                            "labels": ["received"],
                            "received_at": "2026-10-03T10:00:00Z"}
    parts = dict(p.split("=", 1) for p in sent[0]["headers"]["RouterGrowth-Signature"].split(","))
    expected = hmac.new(hook["secret"].encode(), f"{parts['t']}.".encode() + sent[0]["body"], hashlib.sha256).hexdigest()
    assert parts["v1"] == expected and sent[0]["headers"]["RouterGrowth-Event-Type"] == "email.received"

    assert agentmail_post(c, RECEIVED).json()["recorded"] is False and len(sent) == 1

    events = c.get("/v1/events", headers=h).json()
    assert events["count"] == 1 and events["items"][0] == body and events["next_after"] == body["id"]
    again = c.get("/v1/events", params={"after": body["id"]}, headers=h).json()
    assert again["items"] == [] and again["next_after"] == body["id"]

    detail = c.get(f"/v1/webhooks/{hook['webhook_id']}", headers=h).json()
    assert detail["webhook"]["last_status_code"] == 200
    assert [(d["status"], d["attempts"], d["event_type"]) for d in detail["deliveries"]] == [("delivered", 1, "email.received")]


def test_html_only_email_event_carries_the_body_as_text_and_its_links(wired):
    c, h = wired["client"], wired["headers"]
    html = ('<html><head><style>a{color:red}</style></head><body><p>Welcome to Acme Cloud!</p>'
            '<p><a href="https://app.acme.dev/activate?token=abc&amp;u=1">Activate account</a></p></body></html>')
    mail = {**RECEIVED, "event_id": "evt_am_html",
            "message": {**RECEIVED["message"], "message_id": "<m-html@mail>", "preview": "", "text": "", "html": html}}
    assert agentmail_post(c, mail).json()["recorded"] is True
    data = c.get("/v1/events", headers=h).json()["items"][0]["data"]
    assert data["text"] == "Welcome to Acme Cloud!\n\nActivate account <https://app.acme.dev/activate?token=abc&u=1>"
    assert data["text_from_html"] is True and data["preview"].startswith("Welcome to Acme Cloud!")
    assert data["links"] == [{"text": "Activate account", "url": "https://app.acme.dev/activate?token=abc&u=1"}]


def test_agentmail_refuses_bad_signatures_and_drops_unknown_inboxes(wired):
    c, h = wired["client"], wired["headers"]
    other = "whsec_" + base64.b64encode(b"someone-else").decode()
    assert agentmail_post(c, RECEIVED, secret=other).status_code == 400
    assert agentmail_post(c, RECEIVED, stamp=int(time.time()) - 3600).status_code == 400
    stranger = {**RECEIVED, "event_id": "evt_am_2", "message": {**RECEIVED["message"], "inbox_id": "nobody@else.dev"}}
    assert agentmail_post(c, stranger).json() == {"received": True, "recorded": False}
    assert agentmail_post(c, {"event_type": "domain.verified", "event_id": "evt_am_3"}).json()["recorded"] is False
    assert c.get("/v1/events", headers=h).json()["items"] == []


def test_bounce_carries_recipients_and_endpoints_only_get_their_types(wired):
    c, h, sent = wired["client"], wired["headers"], wired["sent"]
    c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/replies", "events": ["email.received"]}, headers=h)
    c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/bounces", "events": ["email.bounced"]}, headers=h)
    bounce = {"event_type": "message.bounced", "event_id": "evt_am_b1",
              "bounce": {"inbox_id": "hello@acme.dev", "thread_id": "thd_2", "message_id": "<m2@mail>",
                         "timestamp": "2026-10-03T10:07:00Z", "type": "Permanent", "sub_type": "General",
                         "recipients": [{"address": "gone@example.com", "status": "bounced"}]}}
    assert agentmail_post(c, bounce).json()["recorded"] is True
    assert [s["url"] for s in sent] == ["https://hooks.acme.dev/bounces"]
    assert json.loads(sent[0]["body"])["data"] == {
        "inbox": "hello@acme.dev", "inbox_id": "hello@acme.dev", "message_id": "<m2@mail>", "thread_id": "thd_2",
        "recipients": ["gone@example.com"], "at": "2026-10-03T10:07:00Z", "type": "Permanent", "sub_type": "General",
        "suppressed": ["gone@example.com"]}
    listed = c.get("/v1/events", params={"types": "email.received"}, headers=h).json()
    assert listed["items"] == []


OOO_BODY = ("Thank you for your email. I am out of the office on vacation through November 29th. I will not be "
            "checking messages during this time. For urgent issues, please contact support@example.com.\n\n-Tim")


def test_out_of_office_from_mailer_daemon_is_no_bounce_and_suppresses_nobody(wired):
    c, h = wired["client"], wired["headers"]
    ooo = {"event_type": "message.received", "event_id": "evt_am_ooo",
           "message": {"inbox_id": "hello@acme.dev", "thread_id": "thd_ooo", "message_id": "<ooo@mail>",
                       "labels": ["received", "unread"], "timestamp": "2026-11-24T18:47:45Z",
                       "from": "mailer-daemon@amazonses.com", "to": ["hello@acme.dev"],
                       "subject": "Out of office Re: data and tools for your agents",
                       "preview": OOO_BODY[:200], "text": OOO_BODY}}
    relayed = {"event_type": "message.bounced", "event_id": "evt_am_ooo_b",
               "bounce": {"inbox_id": "hello@acme.dev", "thread_id": "thd_sent", "message_id": "<sent@mail>",
                          "timestamp": "2026-11-24T18:47:44Z", "type": "Transient", "sub_type": "General",
                          "recipients": [{"address": "tim@example.com", "status": "bounced"}]}}
    assert agentmail_post(c, relayed, msg_id="m_b").json()["recorded"] is True
    assert agentmail_post(c, ooo, msg_id="m_r").json()["recorded"] is True
    events = {e["type"]: e["data"] for e in c.get("/v1/events", headers=h).json()["items"]}
    assert events["email.received"]["auto_reply"] is True
    assert events["email.bounced"]["suppressed"] == []
    assert c.get("/v1/suppressions", headers=h).json()["items"] == []

    dsn = {**ooo, "event_id": "evt_am_dsn", "message": {
        **ooo["message"], "message_id": "<dsn@mail>", "subject": "Undeliverable: Re: back from vacation",
        "text": "Delivery has failed to these recipients: gone@example.com. 550 5.1.1 User unknown", "preview": ""}}
    assert agentmail_post(c, dsn, msg_id="m_d").json()["recorded"] is True
    received = [e["data"] for e in c.get("/v1/events", params={"types": "email.received"}, headers=h).json()["items"]]
    assert [d.get("auto_reply", False) for d in received] == [True, False]

    from app import bounces
    assert bounces.is_auto_reply("Tim <tim@example.com>", "Re: data and tools for your agents",
                                 "Sounds good, I'm on vacation until Monday though") is False
    assert bounces.is_auto_reply("Tim <tim@example.com>", "Automatic reply: data and tools") is True


def test_unipile_events_map_to_the_owning_workspace(wired):
    c, h = wired["client"], wired["headers"]
    assert unipile_post(c, LI_MESSAGE, auth="wrong").status_code == 400
    assert c.post("/v1/inbound/unipile", json=LI_MESSAGE).status_code == 400

    assert unipile_post(c, LI_MESSAGE).json()["recorded"] is True
    assert unipile_post(c, LI_MESSAGE).json()["recorded"] is False
    own = {**LI_MESSAGE, "message_id": "msg_li_2", "sender": {**LI_MESSAGE["sender"], "attendee_provider_id": "ME"}}
    assert unipile_post(c, own).json()["recorded"] is False
    assert unipile_post(c, {**LI_MESSAGE, "message_id": "msg_li_3", "account_id": "acc_unknown"}).json()["recorded"] is False

    assert unipile_post(c, {"event": "new_relation", "account_id": "acc_li_1", "account_type": "LINKEDIN",
                            "user_full_name": "Sam Lee", "user_provider_id": "THEM", "user_public_identifier": "samlee",
                            "user_profile_url": "https://www.linkedin.com/in/samlee/"}).json()["recorded"] is True
    assert unipile_post(c, {"event": "mail_received", "account_id": "acc_gm_1", "email_id": "em_1",
                            "from_attendee": {"display_name": "Jane", "identifier": "jane@example.com"},
                            "to_attendees": [{"identifier": "me@acme.dev"}], "subject": "Hi", "body_plain": "Hello there",
                            "date": "2026-10-03T10:10:00Z"}).json()["recorded"] is True
    assert unipile_post(c, {"AccountStatus": {"account_id": "acc_li_1", "account_type": "LINKEDIN",
                                              "message": "CREDENTIALS"}}).json()["recorded"] is True
    assert unipile_post(c, {"AccountStatus": {"account_id": "acc_li_1", "account_type": "LINKEDIN",
                                              "message": "SYNC_SUCCESS"}}).json()["recorded"] is False

    items = c.get("/v1/events", headers=h).json()["items"]
    assert [i["type"] for i in items] == ["linkedin.message_received", "linkedin.new_connection", "gmail.received",
                                         "account.disconnected"]
    assert items[0]["data"] == {"account": "main", "account_id": "acc_li_1", "chat_id": "chat_1", "message_id": "msg_li_1",
                                "text": "Happy to chat", "sender_id": "THEM", "sender_name": "Sam Lee",
                                "sender_profile_url": "https://www.linkedin.com/in/samlee/", "sent_at": "2026-10-03T10:05:00Z"}
    assert items[1]["data"]["public_identifier"] == "samlee" and items[2]["data"]["text"] == "Hello there"
    assert items[3]["data"]["status"] == "CREDENTIALS" and "linkedin.account" in items[3]["data"]["next_step"]

    page = c.get("/v1/events", params={"limit": 2}, headers=h).json()
    assert page["has_more"] and page["count"] == 2
    rest = c.get("/v1/events", params={"after": page["next_after"]}, headers=h).json()
    assert [i["type"] for i in rest["items"]] == ["gmail.received", "account.disconnected"] and not rest["has_more"]


def test_a_failed_delivery_is_retried_then_the_endpoint_is_switched_off(wired):
    from app import webhooks
    from app.models import WebhookDelivery, WebhookEndpoint

    c, h, sent, answers = wired["client"], wired["headers"], wired["sent"], wired["answers"]
    hook = c.post("/v1/webhooks", json={"url": "https://hooks.acme.dev/rg"}, headers=h).json()["webhook"]
    answers.append(500)
    assert agentmail_post(c, RECEIVED).json()["recorded"] is True

    db = _db()
    d = db.query(WebhookDelivery).one()
    assert (d.status, d.attempts, d.last_status_code, d.last_error) == ("pending", 1, 500, "answered 500")
    assert webhooks.sweep(db) == 0 and len(sent) == 1
    d.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert webhooks.sweep(db) == 1 and len(sent) == 2
    db.refresh(d)
    assert (d.status, d.attempts) == ("delivered", 2)
    assert db.get(WebhookEndpoint, hook["webhook_id"]).failing_since is None

    e = db.get(WebhookEndpoint, hook["webhook_id"])
    e.failing_since = datetime.now(timezone.utc) - timedelta(days=3, minutes=1)
    db.commit(); db.close()
    answers.append(503)
    assert agentmail_post(c, {**RECEIVED, "event_id": "evt_am_9"}).json()["recorded"] is True
    detail = c.get(f"/v1/webhooks/{hook['webhook_id']}", headers=h).json()
    assert detail["webhook"]["enabled"] is False and "PATCH enabled" in detail["webhook"]["disabled_reason"]
    assert detail["deliveries"][0]["status"] == "failed"
    assert agentmail_post(c, {**RECEIVED, "event_id": "evt_am_10"}).json()["recorded"] is True
    assert len(sent) == 3 and c.get("/v1/events", headers=h).json()["count"] == 3


def test_workspaces_do_not_see_each_others_events(wired):
    c = wired["client"]
    assert agentmail_post(c, RECEIVED).json()["recorded"] is True
    other = c.post("/v1/dev/signup", json={"email": "other@example.com", "organization_name": "Other"}).json()
    oh = {"Authorization": f"Bearer {other['api_key']}"}
    assert c.get("/v1/events", headers=oh).json()["items"] == []
    mine = c.get("/v1/events", headers=wired["headers"]).json()
    assert c.get("/v1/events", params={"after": mine["next_after"]}, headers=oh).json()["items"] == []


def test_mcp_events_tool_reads_the_same_stream(wired):
    c, h = wired["client"], wired["headers"]
    assert agentmail_post(c, RECEIVED).json()["recorded"] is True
    assert unipile_post(c, LI_MESSAGE).json()["recorded"] is True
    first = payload_of(tool(c, "events", {"types": ["linkedin.message_received"]}, headers=h))
    assert [i["type"] for i in first["items"]] == ["linkedin.message_received"]
    everything = payload_of(tool(c, "events", {}, headers=h))
    assert everything["count"] == 2
    assert payload_of(tool(c, "events", {"after": everything["next_after"]}, headers=h))["items"] == []


def test_ensure_sources_registers_once_and_adopts_existing(wired, monkeypatch):
    from app import events
    from app.config import get_settings
    from app.models import ProviderWebhook

    settings = get_settings()
    monkeypatch.setattr(settings, "public_api_url", "https://api.example.com")
    monkeypatch.setattr(settings, "agentmail_api_key", "am_key")
    monkeypatch.setattr(settings, "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(settings, "unipile_api_key", "up_key")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._body = code, body
        def json(self): return self._body

    def fake(method, url, **kw):
        calls.append((method, url, kw.get("json")))
        if method == "GET":
            return R(200, {"items": [{"id": "wh_old", "name": "rg-events-users",
                                      "request_url": "https://api.example.com/v1/inbound/unipile"}]})
        if (kw["json"].get("source") == "account_status") and "events" in kw["json"]:
            return R(400, {"detail": "bad events"})
        return R(201, {"webhook_id": "wh_new"})

    monkeypatch.setattr(events, "send", fake)
    db = _db()
    done = events.ensure_sources(db)
    assert sorted(done) == ["unipile:account_status", "unipile:email", "unipile:messaging", "unipile:users (adopted)"]
    posted = [c for c in calls if c[0] == "POST"]
    assert all(c[1].endswith("/api/v1/webhooks") for c in posted) and len(posted) == 4
    headers = {x["key"]: x["value"] for x in posted[0][2]["headers"]}
    assert headers["Unipile-Auth"] == events.unipile_auth()
    assert db.query(ProviderWebhook).filter_by(provider="unipile").count() == 4
    calls.clear()
    assert events.ensure_sources(db) == [] and calls == []
    db.close()
