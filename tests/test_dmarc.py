
import base64
import gzip
import hashlib
import hmac
import io
import json
import time
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")

REPORT_DOMAIN = "dmarc.rg.test"
RESEND_SECRET = "whsec_" + base64.b64encode(b"resend-signing-key").decode()


def report_xml(domain="acme.dev", report_id="r-1", reporter="google.com", ns="", begin=None, rows=None) -> bytes:
    begin = begin or int(datetime(2026, 10, 19, tzinfo=timezone.utc).timestamp())
    rows = rows if rows is not None else [("209.85.220.41", 90, "pass", "pass", "none", domain),
                                          ("198.51.100.7", 10, "fail", "fail", "none", domain)]
    records = "".join(
        f"<record><row><source_ip>{ip}</source_ip><count>{n}</count><policy_evaluated><disposition>{disp}</disposition>"
        f"<dkim>{dkim}</dkim><spf>{spf}</spf></policy_evaluated></row><identifiers><header_from>{hf}</header_from>"
        f"</identifiers><auth_results><dkim><domain>{hf if dkim == 'pass' else 'other.example'}</domain>"
        f"<selector>s1</selector><result>{dkim}</result></dkim><spf><domain>{hf}</domain><result>{spf}</result></spf>"
        f"</auth_results></record>" for ip, n, dkim, spf, disp, hf in rows)
    xmlns = f' xmlns="{ns}"' if ns else ""
    return (f'<?xml version="1.0" encoding="UTF-8"?><feedback{xmlns}><report_metadata><org_name>{reporter}</org_name>'
            f"<email>noreply@{reporter}</email><report_id>{report_id}</report_id><date_range><begin>{begin}</begin>"
            f"<end>{begin + 86399}</end></date_range></report_metadata><policy_published><domain>{domain}</domain>"
            f"<adkim>r</adkim><aspf>r</aspf><p>none</p><sp>none</sp><pct>100</pct></policy_published>{records}</feedback>").encode()


def zipped(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture()
def on(signed_up, monkeypatch):
    from app import dmarc
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "dmarc_report_domain", REPORT_DOMAIN)
    monkeypatch.setattr(get_settings(), "resend_api_key", "re_test")
    monkeypatch.setattr(dmarc, "dmarc_record", lambda domain: None)
    return signed_up


def _db():
    from app.db import SessionLocal
    return SessionLocal()



def test_reports_unpack_from_xml_gzip_and_zip_and_parse_with_or_without_a_namespace():
    from app import dmarc
    plain = report_xml()
    for blob in (plain, gzip.compress(plain), zipped("google.com!acme.dev!1!2.xml", plain),
                 zipped("r.xml.gz", gzip.compress(plain)), b"\xef\xbb\xbf  " + plain):
        docs = dmarc.unpack(blob)
        assert len(docs) == 1 and dmarc.parse_xml(docs[0])["report_id"] == "r-1"
    assert dmarc.unpack(b"%PDF-1.7 not a report") == []

    bis = dmarc.parse_xml(report_xml(ns="urn:ietf:params:xml:ns:dmarc-2.0"))
    assert bis["domain"] == "acme.dev" and bis["reporter"] == "google.com" and bis["policy"]["p"] == "none"
    assert bis["begin"] == datetime(2026, 10, 19, tzinfo=timezone.utc) and bis["end"] - bis["begin"] == timedelta(seconds=86399)
    first, second = bis["records"]
    assert (first["source_ip"], first["count"], first["dkim"], first["spf"]) == ("209.85.220.41", 90, "pass", "pass")
    assert second["dkim_auth"] == [{"domain": "other.example", "selector": "s1", "result": "fail"}]


def test_parsing_refuses_dtds_other_documents_and_oversized_archives(monkeypatch):
    from app import dmarc
    bomb = b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><feedback>&lol;</feedback>'
    for bad in (bomb, b"<html><body>hi</body></html>", b"<feedback><report_metadata/></feedback>", b"<feedback"):
        with pytest.raises(dmarc.ReportError):
            dmarc.parse_xml(bad)
    monkeypatch.setattr(dmarc, "MAX_XML", 1000)
    with pytest.raises(dmarc.ReportError):
        dmarc.unpack(gzip.compress(b"<" + b" " * 5000))
    with pytest.raises(dmarc.ReportError):
        dmarc.unpack(zipped("big.xml", b"<" + b" " * 5000))
    with pytest.raises(dmarc.ReportError):
        dmarc.unpack(b"PK\x03\x04 broken")


def test_the_suggested_record_keeps_the_current_one_and_adds_the_address():
    from app.dmarc import suggested_record
    a = "rabc@dmarc.rg.test"
    assert suggested_record(None, a) == f"v=DMARC1; p=none; rua=mailto:{a}"
    assert suggested_record("v=DMARC1; p=none;", a) == f"v=DMARC1; p=none; rua=mailto:{a}"
    assert (suggested_record("v=DMARC1; p=quarantine; rua=mailto:ops@acme.dev; pct=50", a)
            == f"v=DMARC1; p=quarantine; rua=mailto:ops@acme.dev,mailto:{a}; pct=50")
    assert suggested_record("v=DMARC1; rua=mailto:ops@acme.dev", a) == f"v=DMARC1; rua=mailto:ops@acme.dev,mailto:{a}"
    present = f"v=DMARC1; p=reject; rua=mailto:ops@acme.dev,mailto:{a.upper()}!10m"
    assert suggested_record(present, a) == present



def test_a_report_counts_only_at_the_monitors_address_and_for_its_domain(on):
    from app import dmarc
    c, h, org = on["client"], on["headers"], on["org"]
    db = _db()
    m, created = dmarc.start(db, org, "acme.dev")
    assert created and dmarc.status(m) == "pending_dns" and dmarc.address(m) == f"{m.token}@{REPORT_DOMAIN}"
    assert dmarc.start(db, org, "acme.dev") == (m, False)

    listed = dmarc.check(db, m, record=f"v=DMARC1; p=none; rua=mailto:{dmarc.address(m)}")
    assert listed["includes_report_address"] and dmarc.status(m) == "waiting_for_reports"

    mine = dmarc.monitors_for(db, dmarc.recipients([f"DMARC <{dmarc.address(m).upper()}>"], None))
    assert [x.id for x in mine] == [m.id]
    assert dmarc.monitors_for(db, ["hello@routergrowth.com", f"{m.token}@elsewhere.test"]) == []

    out = dmarc.ingest(db, mine, [("a.xml.gz", gzip.compress(report_xml()))], "test:1")
    assert out == {"monitors": 1, "reports": 1, "stored": 1, "skipped": 0}
    db.refresh(m)
    assert m.reports_count == 1 and dmarc.status(m) == "receiving"
    again = dmarc.ingest(db, mine, [("a.xml", report_xml()), ("b.xml", report_xml(domain="other.dev", report_id="r-2")),
                                    ("c.pdf", b"%PDF")], "test:2")
    assert again["stored"] == 0 and again["reports"] == 2
    assert dmarc.ingest(db, mine, [("d.xml", report_xml(domain="mail.acme.dev", report_id="r-3"))])["stored"] == 1

    dmarc.stop(db, m)
    assert dmarc.status(m) == "stopped"
    assert dmarc.ingest(db, mine, [("e.xml", report_xml(report_id="r-4"))])["stored"] == 0
    db.close()

    events = c.get("/v1/events", headers=h).json()["items"]
    assert [e["type"] for e in events] == ["email.dmarc_report", "email.dmarc_report"]
    data = events[0]["data"]
    assert data["domain"] == "acme.dev" and data["reporter"] == "google.com" and data["messages"] == 100
    assert data["dmarc_pass"] == 90 and data["dmarc_fail"] == 10 and data["pass_rate"] == 0.9 and data["failing_sources"] == 1


def test_two_workspaces_on_one_domain_each_get_their_own_address_and_reports(on, client):
    from app import dmarc
    other = client.post("/v1/dev/signup", json={"email": "ops@rival.dev", "organization_name": "Rival"}).json()
    db = _db()
    mine, _ = dmarc.start(db, on["org"], "acme.dev")
    theirs, _ = dmarc.start(db, other["organization_id"], "acme.dev")
    assert mine.token != theirs.token
    dmarc.ingest(db, dmarc.monitors_for(db, [dmarc.address(mine)]), [("a.xml", report_xml())])
    assert dmarc.summary(db, mine, now=datetime(2026, 10, 21, tzinfo=timezone.utc), ptr=None)["reports"] == 1
    assert dmarc.summary(db, theirs, now=datetime(2026, 10, 21, tzinfo=timezone.utc), ptr=None)["reports"] == 0
    db.close()


def test_the_summary_ranks_senders_names_failing_ones_and_reads_policy_readiness(on):
    from app import dmarc
    db = _db()
    m, _ = dmarc.start(db, on["org"], "acme.dev")
    day = int(datetime(2026, 10, 15, tzinfo=timezone.utc).timestamp())
    dmarc.ingest(db, [m], [("g.xml", report_xml(begin=day)),
                           ("o.xml", report_xml(reporter="Outlook.com", report_id="o-1", begin=day + 86400,
                                                rows=[("209.85.220.41", 50, "pass", "fail", "none", "acme.dev"),
                                                      ("198.51.100.7", 30, "fail", "fail", "quarantine", "acme.dev")]))])
    names = {"209.85.220.41": "mail-sor-f41.google.com", "198.51.100.7": "o1.ptr.sendgrid.net"}
    s = dmarc.summary(db, m, days=30, now=datetime(2026, 10, 20, tzinfo=timezone.utc), ptr=lambda ips: names)
    assert (s["reports"], s["messages"], s["dmarc_pass"], s["dmarc_fail"], s["pass_rate"]) == (2, 180, 140, 40, 0.7778)
    assert [b["reporter"] for b in s["by_reporter"]] == ["google.com", "Outlook.com"]
    top, bad = s["sources"]
    assert (top["source_ip"], top["messages"], top["sender"], top["spf_pass"]) == ("209.85.220.41", 140, "Google", 90)
    assert s["failing_sources"] == [bad] and bad["sender"] == "SendGrid" and bad["dmarc_fail"] == 40
    assert bad["dispositions"] == {"none": 10, "quarantine": 30}
    assert [d["date"] for d in s["daily"]] == ["2026-10-15", "2026-10-16"]
    assert s["readiness"]["verdict"] == "monitoring" and "198.51.100.7 (SendGrid)" in s["readiness"]["advice"]
    assert dmarc.summary(db, m, days=2, now=datetime(2026, 10, 20, tzinfo=timezone.utc), ptr=None)["reports"] == 0

    clean = dmarc.start(db, on["org"], "clean.dev")[0]
    dmarc.ingest(db, [clean], [("c.xml", report_xml(domain="clean.dev", rows=[("209.85.220.41", 500, "pass", "pass", "none", "clean.dev")]))])
    ready = dmarc.summary(db, clean, now=datetime(2026, 10, 20, tzinfo=timezone.utc), ptr=None)
    assert ready["readiness"]["verdict"] == "ready_for_quarantine" and ready["failing_sources"] == []
    db.close()



def resend_post(client, body: dict, secret: str = RESEND_SECRET, msg_id: str = "msg_r1"):
    raw = json.dumps(body).encode()
    stamp = str(int(time.time()))
    key = base64.b64decode(secret.removeprefix("whsec_"))
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{stamp}.".encode() + raw, hashlib.sha256).digest()).decode()
    return client.post("/v1/inbound/resend", content=raw,
                       headers={"svix-id": msg_id, "svix-timestamp": stamp, "svix-signature": f"v1,{sig}",
                                "Content-Type": "application/json"})


class R:
    def __init__(self, code, body): self.status_code, self._body = code, body
    def json(self): return self._body


@pytest.fixture()
def resend(on, monkeypatch):
    from app import dmarc
    from app.models import ProviderWebhook
    db = _db()
    db.add(ProviderWebhook(provider="resend", source="receiving", external_id="wh_r",
                           url="https://api.example.com/v1/inbound/resend", secret=RESEND_SECRET))
    db.commit()
    m, _ = dmarc.start(db, on["org"], "acme.dev")
    addr = dmarc.address(m)
    db.close()
    calls, answers = [], []

    def fake_send(method, url, **kw):
        calls.append((method, url, kw.get("headers")))
        return answers.pop(0) if answers else R(200, {"object": "list", "data": [
            {"id": "att_1", "filename": "google.com!acme.dev.xml.gz", "size": 400, "content_type": "application/gzip",
             "download_url": "https://inbound-cdn.resend.com/em_1/attachments/att_1?signature=x"}]})

    monkeypatch.setattr(dmarc, "send", fake_send)
    monkeypatch.setattr(dmarc, "download", lambda url: gzip.compress(report_xml()))
    return {**on, "address": addr, "calls": calls, "answers": answers}


def received(to, email_id="em_1"):
    return {"type": "email.received", "created_at": "2026-10-20T10:00:00Z",
            "data": {"email_id": email_id, "from": "noreply-dmarc-support@google.com", "to": to,
                     "subject": "Report domain: acme.dev Submitter: google.com", "attachments": [{"id": "att_1"}]}}


def test_resend_delivers_a_report_to_the_workspace_and_ignores_every_other_mail(resend):
    c, h, calls = resend["client"], resend["headers"], resend["calls"]
    assert resend_post(c, received(["hello@routergrowth.com"])).json() == {"received": True, "recorded": False}
    assert calls == []
    assert resend_post(c, {"type": "email.sent", "data": {}}).json()["recorded"] is False

    r = resend_post(c, received([resend["address"]]))
    assert r.status_code == 200 and r.json() == {"received": True, "recorded": True}
    assert calls == [("GET", "https://api.resend.com/emails/receiving/em_1/attachments", {"Authorization": "Bearer re_test"})]
    assert resend_post(c, received([resend["address"]], email_id="em_2")).json()["recorded"] is False
    assert [e["type"] for e in c.get("/v1/events", headers=h).json()["items"]] == ["email.dmarc_report"]


def test_resend_signatures_are_checked_and_a_failed_fetch_asks_for_a_retry(resend):
    c = resend["client"]
    other = "whsec_" + base64.b64encode(b"someone-else").decode()
    assert resend_post(c, received([resend["address"]]), secret=other).status_code == 400
    resend["answers"].append(R(500, {"message": "internal"}))
    r = resend_post(c, received([resend["address"]]))
    assert r.status_code == 503 and r.json()["retry"] is True
    assert resend_post(c, received([resend["address"]])).json()["recorded"] is True


def test_ensure_sources_registers_the_resend_webhook_once_or_adopts_it(on, monkeypatch):
    from app import events
    from app.config import get_settings
    from app.models import ProviderWebhook
    monkeypatch.setattr(get_settings(), "public_api_url", "https://api.example.com")
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw.get("json")))
        if method == "GET":
            return R(200, {"object": "list", "data": [{"id": "wh_other", "endpoint": "https://elsewhere.dev/hook"}]})
        return R(201, {"object": "webhook", "id": "wh_new", "signing_secret": RESEND_SECRET})

    monkeypatch.setattr(events, "send", fake)
    db = _db()
    assert events.ensure_sources(db) == ["resend:receiving"]
    assert calls[-1] == ("POST", "https://api.resend.com/webhooks",
                         {"endpoint": "https://api.example.com/v1/inbound/resend", "events": ["email.received"]})
    assert events.resend_secret(db) == RESEND_SECRET
    calls.clear()
    assert events.ensure_sources(db) == [] and calls == []

    db.query(ProviderWebhook).filter_by(provider="resend").delete()
    db.commit()

    def listed(method, url, **kw):
        calls.append((method, url, kw.get("json")))
        if url.endswith("/webhooks"):
            return R(200, {"data": [{"id": "wh_old", "endpoint": "https://api.example.com/v1/inbound/resend"}]})
        return R(200, {"id": "wh_old", "signing_secret": RESEND_SECRET})

    monkeypatch.setattr(events, "send", listed)
    assert events.ensure_sources(db) == ["resend:receiving (adopted)"]
    assert [c[0] for c in calls] == ["GET", "GET"]
    db.close()





def test_off_by_default_and_unlisted():
    from app import catalog
    from app.config import Settings
    assert Settings.model_fields["dmarc_report_domain"].default == ""
    for cap in ("email.dmarc_monitor", "email.dmarc_report"):
        assert catalog.CAPABILITIES[cap]["listed"] is False
        assert cap in catalog.PROVIDERS["routergrowth"]["capabilities"]
        assert cap not in catalog.listed_capabilities()
