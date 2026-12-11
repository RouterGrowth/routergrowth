
import base64
import email
import importlib
import json

import pytest

from app.catalog import CAPABILITIES, PROVIDERS, effective_status, is_listed

BASE = "https://backend.composio.dev/api/v3.1"
ORG = "org_ABC123xyz"
Err = importlib.import_module("app.errors").ApiError
GM = importlib.import_module("app.adapters.googlemail")
OL = importlib.import_module("app.adapters.outlook")
APPS = {"gmail": (GM, "GoogleMailAdapter"), "outlook": (OL, "OutlookAdapter")}
PARENT = "18c2f0a1b2c3d4e5"
GRAPH_ID = "AAMkAGI2TG93AAA_abc-DEF012345678="


class _Store:
    def __init__(self):
        self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


def _adapter(ns, mailbox="jane@acme.com"):
    mod, cls = APPS[ns]
    a = getattr(mod, cls)(0)
    store = _Store()
    store.put(mod.KIND, "main", "ca_1", {"status": "OK", "user_id": f"{ORG}:{mod.TOOLKIT}:main",
                                         "connected_at": "2026-12-08T10:00:00Z", "mailbox": mailbox})
    a.context = {"organization_id": ORG, "resources": store}
    return a


class _R:
    def __init__(self, code, body):
        self.status_code, self._b, self.content, self.text = code, body, b"x", json.dumps(body)
    def json(self): return self._b


@pytest.fixture
def app(monkeypatch):
    c = GM.composio
    assert OL.composio is c
    monkeypatch.setattr(c.get_settings(), "composio_api_key", "ak_test")
    monkeypatch.setattr(c.get_settings(), "composio_base_url", BASE)
    seen, answers = [], {}

    def fake(method, url, **kw):
        assert (method, url) == ("POST", f"{BASE}/tools/execute/proxy")
        body = kw["json"]
        seen.append(body)
        key = (body["method"], body["endpoint"])
        if key not in answers:
            return _R(200, {"status": 404, "data": {"error": {"message": "not found"}}})
        answer = answers[key]
        status, data = answer(body) if callable(answer) else answer
        return _R(200, {"status": status, "data": data})
    monkeypatch.setattr(c, "send", fake)
    return type("A", (), {"seen": seen, "answers": answers})


def _run(a, capability, payload):
    checked = a.validate_input(capability, payload)
    resp = a.execute(capability, checked, None)
    return a.classify(capability, resp), a.normalize(capability, resp), resp, checked


def _query(sent: dict) -> dict:
    return {p["name"]: p["value"] for p in sent.get("parameters") or [] if p["type"] == "query"}


def _mime(sent: dict):
    return email.message_from_bytes(base64.urlsafe_b64decode(sent["body"]["raw"]))


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")







def test_googlemail_reply_to_an_unknown_parent_sends_nothing(app):
    outcome, _, _, _ = _run(_adapter("gmail"), "gmail.send", {"to": ["bob@buyer.io"], "text": "hi", "in_reply_to": PARENT})
    assert outcome.kind == "provider_error" and not outcome.billable
    assert [s["method"] for s in app.seen] == ["GET"]


@pytest.mark.parametrize("payload, said", [
    ({"to": [], "text": "x"}, "to must not be empty"),
    ({"to": ["not-an-address"], "text": "x"}, "valid email"),
    ({"to": ["a@b.io"]}, "text or html"),
    ({"to": [f"p{i}@b.io" for i in range(51)], "text": "x"}, "At most 50"),
    ({"to": ["a@b.io"], "text": "x", "in_reply_to": "../../drafts"}, "in_reply_to"),
])
def test_send_input_is_checked_before_anything_runs(app, payload, said):
    for ns in APPS:
        with pytest.raises(Err) as e:
            _adapter(ns).validate_input(f"{ns}.send", payload)
        assert said in e.value.message
    assert app.seen == []



def _gmail_message(mid, subject, text, html="", labels=("INBOX", "UNREAD")):
    parts = [{"mimeType": "text/plain", "body": {"data": _b64(text)}}]
    if html:
        parts.append({"mimeType": "text/html", "body": {"data": _b64(html)}})
    parts.append({"mimeType": "application/pdf", "filename": "deck.pdf", "body": {"attachmentId": "att1"}})
    return {"id": mid, "threadId": "18c2f0a1b2c3d4e0", "labelIds": list(labels), "snippet": text[:20], "internalDate": "1765188000000",
            "payload": {"mimeType": "multipart/mixed", "headers": [
                {"name": "From", "value": "Bob Buyer <bob@buyer.io>"}, {"name": "To", "value": "jane@acme.com, Sam <sam@acme.com>"},
                {"name": "Subject", "value": subject}], "parts": [{"mimeType": "multipart/alternative", "parts": parts[:-1]}, parts[-1]]}}






def test_googlemail_html_only_email_is_read_as_text(app):
    raw = _gmail_message("18c2f0a1b2c3d4e5", "Hi", "x")
    raw["payload"] = {"mimeType": "text/html", "headers": raw["payload"]["headers"],
                      "body": {"data": _b64("<style>p{}</style><p>Hello&nbsp;Jane</p><p>Call&amp;me</p>")}}
    app.answers[("GET", f"{GM.API}/messages/18c2f0a1b2c3d4e5")] = (200, raw)
    _, out, _, _ = _run(_adapter("gmail"), "gmail.messages", {"message_id": "18c2f0a1b2c3d4e5"})
    assert out["messages"][0]["text"] == "Hello\xa0Jane\nCall&me" and not out["messages"][0]["has_attachments"]


def test_googlemail_empty_mailbox_is_a_read(app):
    app.answers[("GET", f"{GM.API}/messages")] = (200, {"resultSizeEstimate": 0})
    outcome, out, _, _ = _run(_adapter("gmail"), "gmail.messages", {})
    assert outcome.kind == "succeeded" and outcome.detail == "no email matched" and out["messages"] == []


def test_googlemail_revoked_access_marks_the_mailbox(app):
    app.answers[("POST", f"{GM.API}/messages/send")] = (401, {"error": {"code": 401, "message": "Invalid Credentials"}})
    a = _adapter("gmail")
    outcome, _, resp, checked = _run(a, "gmail.send", {"to": ["bob@buyer.io"], "text": "hi"})
    assert outcome.kind == "provider_error" and "reconnect" in outcome.detail and not outcome.billable
    assert a.context["resources"].get(GM.KIND, "main")["meta"]["status"] == "REVOKED"
    assert a.cost("gmail.send", checked, resp) == (0, "estimated")


def test_identify_reads_the_address(app):
    app.answers[("GET", f"{GM.API}/profile")] = (200, {"emailAddress": "Jane@Acme.com", "messagesTotal": 12})
    app.answers[("GET", f"{OL.API}/me")] = (200, {"mail": None, "userPrincipalName": "Sam@Acme.onmicrosoft.com"})
    assert GM.GoogleMailAdapter(0)._identify("ca_1", "u") == {"mailbox": "jane@acme.com"}
    assert OL.OutlookAdapter(0)._identify("ca_1", "u") == {"mailbox": "sam@acme.onmicrosoft.com"}





def test_outlook_send_that_fails_after_the_draft_says_where_it_is(app):
    app.answers[("POST", f"{OL.API}/me/messages")] = (201, {"id": GRAPH_ID})
    app.answers[("POST", f"{OL.API}/me/messages/{GRAPH_ID.replace('=', '%3D')}/send")] = (
        403, {"error": {"code": "ErrorAccessDenied", "message": "Access is denied."}})
    outcome, _, _, _ = _run(_adapter("outlook"), "outlook.send", {"to": ["bob@buyer.io"], "text": "hi"})
    assert outcome.kind == "provider_error" and "Access is denied" in outcome.detail and "Drafts" in outcome.detail






def test_outlook_search_never_mixes_with_filter_or_order(app):
    app.answers[("GET", f"{OL.API}/me/messages")] = (200, {"value": []})
    _run(_adapter("outlook"), "outlook.messages", {"search": 'pricing "quote"', "to": "jane@acme.com", "after": "2026-12-01T09:30:00Z"})
    q = _query(app.seen[0])
    assert q["$search"] == '"pricing  quote  to:jane@acme.com received>=2026-12-01"' and "$filter" not in q and "$orderby" not in q


@pytest.mark.parametrize("payload, said", [
    ({"cursor": "https://evil.example/me/messages"}, "cursor"),
    ({"folder": "../users"}, "folder"),
    ({"thread_id": GRAPH_ID, "search": "x"}, "thread_id cannot be combined"),
    ({"message_id": "a/b"}, "message_id"),
    ({"limit": 51}, "limit"),
])
def test_outlook_read_input_is_checked(app, payload, said):
    with pytest.raises(Err) as e:
        _adapter("outlook").validate_input("outlook.messages", payload)
    assert said in e.value.message and app.seen == []



def test_a_mailbox_that_is_not_connected_is_told_how(app):
    for ns, (mod, cls) in APPS.items():
        a = getattr(mod, cls)(0)
        a.context = {"organization_id": ORG, "resources": _Store()}
        with pytest.raises(Err) as e:
            a.validate_input(f"{ns}.send", {"to": ["a@b.io"], "text": "x"})
        assert f"{ns}.account" in e.value.message


SLUG = {"gmail": "googlemail", "outlook": "outlook"}


def test_gmail_and_microsoft_are_live_and_listed():
    live = {"gmail": True, "outlook": True}
    for ns, (mod, _) in APPS.items():
        provider = PROVIDERS[SLUG[ns]]
        assert provider["account"] == ("active" if live[ns] else "pending")
        assert set(provider["capabilities"]) == set(mod.ENDPOINTS) == set(mod.PRICING)
        assert mod.VERIFIED == (set(mod.ENDPOINTS) if live[ns] else set())
        for cap in mod.ENDPOINTS:
            assert is_listed(cap) == live[ns]
            assert effective_status(cap) == ("live" if live[ns] else "coming_soon")
            assert CAPABILITIES[cap]["offers"] == [{**CAPABILITIES[cap]["offers"][0], "provider": SLUG[ns]}]
            assert CAPABILITIES[cap]["offers"][0]["price_micro"] == mod.PRICING[cap]["base"]
            assert "\u2014" not in CAPABILITIES[cap]["summary"]
        assert mod.PRICING[f"{ns}.account"] == mod.PRICING[f"{ns}.accounts"] == {"base": 0, "per_result": 0}
    registry = importlib.import_module("app.adapters")
    assert {"googlemail", "outlook"} <= set(registry.LIVE_ADAPTERS)


def test_gmail_left_unipile():
    unipile = importlib.import_module("app.adapters.unipile")
    assert not [c for c in unipile.ENDPOINTS if c.startswith("gmail.")] and not [c for c in unipile.PRICING if c.startswith("gmail.")]
    assert not [c for c in PROVIDERS["unipile"]["capabilities"] if c.startswith("gmail.")]
    assert not [c for c in CAPABILITIES if c.startswith("googlemail.")]
    assert "9.625" not in json.dumps(CAPABILITIES["gmail.account"]) and "monthly" in CAPABILITIES["gmail.account"]["summary"]
    assert GM.KIND == "gmail_account" and importlib.import_module("app.clients").TAGGABLE["gmail_account"] == "googlemail"
    assert importlib.import_module("app.clients").TAGGABLE["outlook_account"] == "outlook"





def test_received_reads_the_inbox_since_a_moment_as_events(app):
    app.answers[("GET", f"{GM.API}/messages")] = (200, {"messages": [{"id": "18c2f0a1b2c3d4e5"}, {"id": "18c2f0a1b2c3d4e6"}]})
    app.answers[("GET", f"{GM.API}/messages/18c2f0a1b2c3d4e5")] = (200, _gmail_message("18c2f0a1b2c3d4e5", "Re: Pricing?", "Yes please"))
    a = _adapter("gmail")
    found = a.received("main", "2026-12-01T00:00:00Z")
    assert _query(app.seen[0]) == {"maxResults": "50", "labelIds": "INBOX", "q": "after:1796083200"}
    assert _query(app.seen[1]) == {"format": "metadata"}
    assert len(found) == 1
    assert found[0]["from"] == {"name": "Bob Buyer", "email": "bob@buyer.io"} and found[0]["message_id"] == "18c2f0a1b2c3d4e5"
    assert found[0]["account"] == "main" and found[0]["text"] == "Yes please" and "html" not in found[0]
    sequences = importlib.import_module("app.sequences")
    assert sequences._event_email(found[0]["from"]) == "bob@buyer.io"


def test_received_is_quiet_on_a_mailbox_that_is_not_connected(app):
    a = _adapter("gmail")
    a.context["resources"].put(GM.KIND, "main", "ca_1", {"status": "REVOKED", "user_id": "u"})
    assert a.received("main", "2026-12-01T00:00:00Z") == [] and app.seen == []
