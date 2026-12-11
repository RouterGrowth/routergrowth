import pytest

from app.models import OrganizationResource, Suppression, Touch
from tests.test_webhooks import AGENTMAIL_SECRET, agentmail_post


def _db():
    from app.db import SessionLocal
    return SessionLocal()


@pytest.fixture()
def agency(signed_up):
    from app.models import ProviderWebhook
    db, org = _db(), signed_up["org"]
    db.add_all([
        OrganizationResource(organization_id=org, provider="agentmail", kind="domain", name="acme-mail.dev",
                             external_id="acme-mail.dev", meta={}),
        OrganizationResource(organization_id=org, provider="agentmail", kind="domain", name="globex-mail.dev",
                             external_id="globex-mail.dev", meta={}),
        OrganizationResource(organization_id=org, provider="agentmail", kind="inbox", name="sdr@acme-mail.dev",
                             external_id="sdr@acme-mail.dev", meta={"domain": "acme-mail.dev"}),
        OrganizationResource(organization_id=org, provider="agentmail", kind="inbox", name="sdr@globex-mail.dev",
                             external_id="sdr@globex-mail.dev", meta={"domain": "globex-mail.dev"}),
        OrganizationResource(organization_id=org, provider="agentmail", kind="inbox", name="own@agency.dev",
                             external_id="own@agency.dev", meta={}),
        ProviderWebhook(provider="agentmail", source="events", external_id="wh_c1",
                        url="https://api.example.com/v1/inbound/agentmail", secret=AGENTMAIL_SECRET),
    ])
    db.commit(); db.close()
    c, h = signed_up["client"], signed_up["headers"]
    for name, domain in (("acme", "acme-mail.dev"), ("globex", "globex-mail.dev")):
        r = c.post("/v1/clients/assign", headers=h, json={"client": name, "domains": [domain]})
        assert r.status_code == 200 and r.json()["assigned"][0]["client"] == name, r.text
    return signed_up


def _send(c, h, inbox, to, **routing):
    return c.post("/v1/run", headers=h, json={
        "capability": "email.send", "routing": {"max_cost": "0.05", **routing},
        "input": {"inbox_id": inbox, "to": [to], "subject": "Hi", "text": "Hello"}})


ACME, GLOBEX, OWN = "sdr@acme-mail.dev", "sdr@globex-mail.dev", "own@agency.dev"




def test_the_repeat_rule_is_per_client_with_its_own_window(agency):
    c, h = agency["client"], agency["headers"]
    first = _send(c, h, ACME, "sam@prospect.com")
    assert first.status_code == 200, first.text
    again = _send(c, h, ACME, "sam@prospect.com")
    assert again.status_code == 409 and again.json()["error"]["code"] == "repeat_touch"
    assert _send(c, h, GLOBEX, "sam@prospect.com").status_code == 200
    assert _send(c, h, OWN, "sam@prospect.com").status_code == 200
    assert _send(c, h, GLOBEX, "sam@prospect.com").status_code == 409

    assert c.get("/v1/outbound-guard", headers=h, params={"client": "acme"}).json()["repeat_touch_days"] == 30
    off = c.post("/v1/outbound-guard", headers=h, json={"client": "acme", "repeat_touch_days": 0})
    assert off.status_code == 200 and off.json()["repeat_touch_days"] == 0, off.text
    assert _send(c, h, ACME, "sam@prospect.com").status_code == 200
    assert _send(c, h, GLOBEX, "sam@prospect.com").status_code == 409
    assert c.get("/v1/outbound-guard", headers=h).json()["repeat_touch_days"] == 30
    db = _db()
    assert sorted(t.client for t in db.query(Touch).filter_by(value="sam@prospect.com")) == ["", "acme", "acme", "globex"]
    db.close()


def test_each_client_has_its_own_suppression_list_under_the_workspace_one(agency):
    c, h = agency["client"], agency["headers"]
    a = c.post("/v1/suppressions", headers=h, json={"subjects": ["jo@prospect.com"], "reason": "unsubscribe",
                                                    "client": "acme"})
    assert a.status_code == 200 and a.json()["client"] == "acme" and a.json()["added"], a.text
    blocked = _send(c, h, ACME, "jo@prospect.com")
    assert blocked.status_code == 403 and blocked.json()["error"]["code"] == "suppressed"
    assert blocked.json()["error"]["details"]["client"] == "acme"
    assert _send(c, h, GLOBEX, "jo@prospect.com").status_code == 200
    assert c.post("/v1/suppressions", headers=h, json={"subjects": ["jo@prospect.com"], "client": "globex"}
                  ).json()["client"] == "globex"
    c.post("/v1/suppressions", headers=h, json={"subjects": ["all@prospect.com"]})
    for inbox in (ACME, GLOBEX, OWN):
        assert _send(c, h, inbox, "all@prospect.com").status_code == 403

    assert c.get("/v1/suppressions", headers=h).json()["total"] == 3
    assert [x["value"] for x in c.get("/v1/suppressions", headers=h, params={"client": "acme"}).json()["items"]] == ["jo@prospect.com"]
    assert [x["value"] for x in c.get("/v1/suppressions", headers=h, params={"client": "none"}).json()["items"]] == ["all@prospect.com"]
    gone = c.post("/v1/suppressions/remove", headers=h, json={"subjects": ["jo@prospect.com"], "client": "acme"})
    assert gone.json()["removed"] == ["jo@prospect.com"]
    assert _send(c, h, ACME, "jo@prospect.com").status_code == 200
    assert _send(c, h, GLOBEX, "jo@prospect.com", allow_repeat=True).status_code == 403


def test_a_hard_bounce_or_a_complaint_goes_on_the_senders_list_by_itself(agency):
    c, h = agency["client"], agency["headers"]

    def event(kind, key, inbox, who, type_="Permanent", n=[0]):
        n[0] += 1
        return agentmail_post(c, {"event_type": kind, "event_id": f"evt_c_{n[0]}", key: {
            "inbox_id": inbox, "thread_id": "t", "message_id": f"<m{n[0]}@mail>", "timestamp": "2026-11-26T10:00:00Z",
            "type": type_, "sub_type": "General", "recipients": [{"address": who}]}}, msg_id=f"msg_c_{n[0]}")

    assert event("message.bounced", "bounce", ACME, "gone@prospect.com").json()["recorded"] is True
    assert event("message.bounced", "bounce", ACME, "full@prospect.com", type_="Transient").json()["recorded"] is True
    assert event("message.complained", "complaint", OWN, "angry@prospect.com").json()["recorded"] is True

    db = _db()
    rows = {(s.value, s.client, s.reason) for s in db.query(Suppression).filter_by(organization_id=agency["org"])}
    db.close()
    assert rows == {("gone@prospect.com", "acme", "bounce"), ("angry@prospect.com", "", "complaint")}
    assert _send(c, h, ACME, "gone@prospect.com").status_code == 403
    assert _send(c, h, GLOBEX, "gone@prospect.com").status_code == 200
    assert _send(c, h, GLOBEX, "angry@prospect.com").status_code == 403
    ev = c.get("/v1/events", headers=h, params={"types": "email.bounced"}).json()["items"]
    assert {(e["data"].get("client"), tuple(e["data"]["suppressed"])) for e in ev} == {
        ("acme", ("gone@prospect.com",)), ("acme", ())}


def test_the_clients_listing_and_a_mailbox_of_its_own(agency):
    c, h = agency["client"], agency["headers"]
    _send(c, h, ACME, "sam@prospect.com")
    c.post("/v1/suppressions", headers=h, json={"subjects": ["jo@prospect.com"], "client": "acme"})
    moved = c.post("/v1/clients/assign", headers=h, json={"client": "initech", "inboxes": [GLOBEX, "nobody@x.dev"]}).json()
    assert moved["assigned"][0]["client"] == "initech" and moved["missing"] == [{"type": "inbox", "name": "nobody@x.dev"}]
    out = c.get("/v1/clients", headers=h).json()
    by = {x["client"]: x for x in out["clients"]}
    assert set(by) == {"acme", "globex", "initech"}
    assert by["acme"]["domains"] == ["acme-mail.dev"] and by["acme"]["inboxes"] == [ACME]
    assert by["acme"]["suppressions"] == 1 and by["acme"]["all_time"]["runs"] == 1
    assert by["globex"]["inboxes"] == [] and by["initech"]["inboxes"] == [GLOBEX]
    c.post("/v1/clients/assign", headers=h, json={"client": "", "inboxes": [GLOBEX]})
    assert {x["client"]: x["inboxes"] for x in c.get("/v1/clients", headers=h).json()["clients"]}["globex"] == [GLOBEX]


def test_a_workspace_with_no_clients_behaves_as_before(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    assert _send(c, h, "inb_test", "sam@prospect.com").status_code == 200
    assert _send(c, h, "inb_test", "sam@prospect.com").status_code == 409
    c.post("/v1/suppressions", headers=h, json={"subjects": ["jo@prospect.com"]})
    assert _send(c, h, "inb_test", "jo@prospect.com").status_code == 403
    assert c.get("/v1/clients", headers=h).json()["clients"] == []


def test_a_connected_account_carries_a_client_too(agency):
    c, h = agency["client"], agency["headers"]
    db = _db()
    db.add(OrganizationResource(organization_id=agency["org"], provider="unipile", kind="linkedin_account",
                                name="acme-founder", external_id="acc_li_acme", meta={}))
    db.commit(); db.close()
    r = c.post("/v1/clients/assign", headers=h, json={"client": "acme", "accounts": ["acme-founder"]})
    assert r.json()["assigned"] == [{"type": "account", "kind": "linkedin_account", "name": "acme-founder", "client": "acme"}]
    who = "https://www.linkedin.com/in/jane-doe"

    def message():
        return c.post("/v1/run", headers=h, json={"capability": "linkedin.message", "routing": {"max_cost": "0.05"},
                                                  "input": {"profile_url": who, "text": "hi"}})

    c.post("/v1/suppressions", headers=h, json={"subjects": [who], "client": "globex"})
    assert message().json().get("error", {}).get("code") != "suppressed"
    c.post("/v1/suppressions", headers=h, json={"subjects": [who], "client": "acme"})
    blocked = message()
    assert blocked.status_code == 403 and blocked.json()["error"]["details"]["client"] == "acme"
    assert c.get("/v1/clients", headers=h).json()["clients"][0]["accounts"] == [{"network": "linkedin", "name": "acme-founder"}]
