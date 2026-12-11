
import importlib
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.base import RawProviderResponse
from app.catalog import effective_status, provider_status


def _fresh():
    return importlib.import_module("app.adapters.agentmail")


def _adapter(org="org_ABC123xyz"):
    a = _fresh().AgentMailAdapter(0)
    a.context = {"organization_id": org}
    return a


def test_status_and_namespacing():
    am = _fresh()
    assert provider_status("agentmail") == "live"
    for cap in ("email.inbox", "email.inboxes", "email.send", "email.messages", "email.domain"):
        assert effective_status(cap) == "live"
    assert am.org_prefix("org_ABC123xyz") == "rg-abc123xy"
    assert am.inbox_username("org_ABC123xyz", "Outreach Q4!") == "rg-abc123xy-outreach-q4"
    assert am.inbox_username("org_ABC123xyz", "") == "rg-abc123xy-main"


def test_validate_enforces_ownership_and_shape():
    a = _adapter()
    Err = importlib.import_module("app.errors").ApiError
    ok = a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "a@b.co", "subject": "hi", "text": "x"})
    assert ok["inbox_id"] == "rg-abc123xy-main@agentmail.to"
    with pytest.raises(Err) as e:
        a.validate_input("email.send", {"inbox_id": "rg-other000-main@agentmail.to", "to": "a@b.co", "subject": "hi", "text": "x"})
    assert e.value.code == "forbidden"
    with pytest.raises(Err):
        a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "not-an-email", "subject": "hi", "text": "x"})
    with pytest.raises(Err):
        a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "a@b.co", "text": "x"})
    with pytest.raises(Err):
        a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "a@b.co", "subject": "s"})
    a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "a@b.co", "text": "x", "in_reply_to": "msg_1"})
    no_ctx = _fresh().AgentMailAdapter(0)
    no_ctx.context = {}
    with pytest.raises(Err):
        no_ctx.validate_input("email.inbox", {})


@pytest.mark.parametrize("after, expected", [
    ("2026-09-14T19:27:56.242334+00:00", "2026-09-14T19:27:56.242Z"),
    ("2026-09-14T20:27:56.242999+01:00", "2026-09-14T19:27:56.242Z"),
    ("2026-09-14T19:27:56Z", "2026-09-14T19:27:56.000Z"),
    ("2026-09-14T19:27:56.242Z", "2026-09-14T19:27:56.242Z"),
])
def test_messages_after_normalized_on_wire(monkeypatch, after, expected):
    import httpx

    a = _adapter()
    original = {"inbox_id": "rg-abc123xy-main@agentmail.to", "limit": 50,
                "after": after, "labels": ["received"]}
    payload = a.validate_input("email.messages", original)
    assert payload["after"] == expected
    assert original["after"] == after
    calls = []

    def get(url, **kwargs):
        request = httpx.Request("GET", url, params=kwargs["params"])
        assert request.url.params["after"] == expected
        assert request.url.params["limit"] == "50"
        assert request.url.params.get_list("labels") == ["received"]
        calls.append(request)
        return httpx.Response(200, json={"messages": [], "count": 0})

    monkeypatch.setattr(_fresh().httpx, "get", get)
    assert a.execute("email.messages", payload, None).status_code == 200
    assert len(calls) == 1


@pytest.mark.parametrize("after", ["", "yesterday", "2026-09-14", "2026-09-14T19:27:56", "2026-02-30T12:00:00Z", 123, []])
def test_messages_reject_invalid_after_before_provider(after):
    Err = importlib.import_module("app.errors").ApiError
    with pytest.raises(Err) as exc:
        _adapter().validate_input("email.messages", {"inbox_id": "rg-abc123xy-main@agentmail.to", "after": after})
    assert exc.value.code == "invalid_request"
    assert "after" in exc.value.message




def test_single_read_of_an_html_only_email_gives_text_and_links():
    a = _adapter()
    html = """<html><head><title>Welcome</title><style>.b{color:#fff}</style></head><body>
      <div style="display:none;max-height:0">Preheader nobody sees <a href="https://t.acme.dev/hidden">x</a></div>
      <table><tr><td><a href="https://acme.dev/"><img src="logo.png" alt="Acme"></a></td></tr>
      <tr><td><h1>Welcome to Acme Cloud!</h1><p>Hi Jordan,<br>confirm your email to start.</p>
      <p><a class="b" href="https://app.acme.dev/activate?token=abc&amp;u=1">Activate account</a></p>
      <p>Or paste this link: <a href="https://app.acme.dev/activate?token=abc&amp;u=1">https://app.acme.dev/activate?token=abc&amp;u=1</a></p>
      <p>Questions? <a href="mailto:help@acme.dev">Write to us</a>.</p></td></tr></table>
      <img src="https://t.acme.dev/open.gif" width="1" height="1" style="display:none"><script>track()</script></body></html>"""
    message = {"message_id": "m9", "thread_id": "t9", "from": "Acme <no-reply@acme.dev>", "to": ["me@getacme.com"],
               "subject": "Welcome to Acme Cloud!", "preview": "", "html": html, "labels": ["received"], "timestamp": "2026-11-18T11:16:05Z"}
    row = a.normalize("email.messages", RawProviderResponse(200, {"count": 1, "_single": True, "messages": [message]}, 10))["messages"][0]
    assert row["html"] is True and row["text_from_html"] is True
    assert row["text"] == ("Acme <https://acme.dev/>\n\nWelcome to Acme Cloud!\n\nHi Jordan,\nconfirm your email to start.\n\n"
                           "Activate account <https://app.acme.dev/activate?token=abc&u=1>\n\n"
                           "Or paste this link: <https://app.acme.dev/activate?token=abc&u=1>\n\nQuestions? Write to us.")
    assert row["links"] == [{"text": "Acme", "url": "https://acme.dev/"},
                            {"text": "Activate account", "url": "https://app.acme.dev/activate?token=abc&u=1"}]
    assert row["preview"].startswith("Acme <https://acme.dev/>")
    both = a.normalize("email.messages", RawProviderResponse(200, {"count": 1, "_single": True, "messages": [
        {**message, "text": "Welcome. Activate: https://app.acme.dev/activate?token=abc&u=1"}]}, 10))["messages"][0]
    assert both["text"].startswith("Welcome. Activate:") and both["text_from_html"] is False and len(both["links"]) == 2
    listed = a.normalize("email.messages", RawProviderResponse(200, {"count": 1, "messages": [message]}, 10))["messages"][0]
    assert listed["preview"] == "" and not {"text", "links", "html", "text_from_html"} & set(listed)


def test_html_to_text_edges():
    from app.html_text import MAX_LINKS, html_to_text, read_body
    assert html_to_text(None) == ("", []) and html_to_text("   ") == ("", [])
    assert read_body(None, None) == {"text": "", "text_from_html": False, "links": []}
    text, links = html_to_text('Tom &amp; Jerry<ul><li>one</li><li><a href="https://x.co/a">two</a></li></ul>'
                               '<a href="https://x.co/img"><img src="i.png"></a> <a href="#top">top</a> <a href="javascript:x()">run</a>')
    assert text == "Tom & Jerry\n\n- one\n- two <https://x.co/a>\n\n<https://x.co/img> top run"
    assert links == [{"text": "two", "url": "https://x.co/a"}, {"text": "", "url": "https://x.co/img"}]
    text, links = html_to_text('<div style="display: none"><p>Reset your password: <a href="https://x.co/reset">here</a>')
    assert text == "Reset your password: here <https://x.co/reset>" and links[0]["url"] == "https://x.co/reset"
    text, links = html_to_text('<head><style>p{}</style><body><a href="https://x.co/very\nlong">go</a>')
    assert text == "go <https://x.co/verylong>"
    many = "".join(f'<a href="https://x.co/{i % 150}">l{i}</a> ' for i in range(300)) + '<a href="https://x.co/last">open'
    text, links = html_to_text(many)
    assert len(links) == MAX_LINKS and text.endswith("open <https://x.co/last>")
    assert read_body("  \n", "<p>hello</p>", max_text=3) == {"text": "hel", "text_from_html": True, "links": []}


def test_executor_hands_organization_context_to_adapters(signed_up):
    signed_up["client"].post("/v1/wallet/topups/checkout", json={"amount": "20"}, headers=signed_up["headers"])
    r = signed_up["client"].post("/v1/run", json={"capability": "email.inbox", "input": {"name": "outreach", "domain": "getacme.com"}},
                                 headers=signed_up["headers"]).json()
    assert r["status"] == "succeeded" and r["result"]["simulated"] is True
    assert r["result"]["inbox_id"] == "outreach@getacme.com"
    r = signed_up["client"].post("/v1/run", json={"capability": "email.inbox", "input": {"name": "outreach"}},
                                 headers=signed_up["headers"])
    assert r.status_code == 400 and "domain" in r.json()["error"]["message"]


def test_executor_context_carries_key_and_environment(signed_up, monkeypatch):
    import app.executor as ex

    real, seen = ex.get_adapter, []

    def spy(provider, capability):
        adapter = real(provider, capability)
        seen.append(adapter)
        return adapter

    monkeypatch.setattr(ex, "get_adapter", spy)
    signed_up["client"].post("/v1/wallet/topups/checkout", json={"amount": "20"}, headers=signed_up["headers"])
    r = signed_up["client"].post("/v1/run", json={"capability": "email.inbox", "input": {"name": "ctx", "domain": "getacme.com"}},
                                 headers=signed_up["headers"]).json()
    assert r["status"] == "succeeded", r
    ctx = seen[-1].context
    assert ctx["organization_id"] == signed_up["org"]
    assert ctx["environment"] == "test"
    assert "api_key_id" in ctx and ctx["api_key_id"]
    assert ctx["resources"] is not None


class _Store:
    def __init__(self): self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]




def test_resource_store_persists_per_organization(signed_up):
    ex = importlib.import_module("app.executor")
    db = importlib.import_module("app.db").SessionLocal()
    try:
        store = ex.ResourceStore(db, signed_up["org"], "agentmail")
        assert store.get("domain", "mail.example.com") is None
        store.put("domain", "mail.example.com", "dom_1", {"status": "PENDING"})
        store.put("domain", "mail.example.com", "dom_1", {"status": "VERIFIED"})
        assert store.get("domain", "mail.example.com")["meta"]["status"] == "VERIFIED"
        assert store.find_by_external_id("domain", "dom_1")["name"] == "mail.example.com"
        other = ex.ResourceStore(db, "org_someone_else", "agentmail")
        assert other.get("domain", "mail.example.com") is None
        assert [r["name"] for r in store.list("domain")] == ["mail.example.com"]
    finally:
        db.close()
    signed_up["client"].post("/v1/wallet/topups/checkout", json={"amount": "20"}, headers=signed_up["headers"])
    r = signed_up["client"].post("/v1/run", json={"capability": "email.domain", "input": {"domain": "mail.example.com"}},
                                 headers=signed_up["headers"]).json()
    assert r["status"] == "succeeded" and r["result"]["simulated"] is True and r["result"]["status"] == "PENDING"




def test_existing_inbox_from_registry_is_never_billed_again():
    a = _adapter()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    body = {"inbox_id": "rg-abc123xy-main@agentmail.to", "email": "rg-abc123xy-main@agentmail.to", "created_at": now, "_existed": True}
    o = a.classify("email.inbox", RawProviderResponse(200, body, 10))
    assert o.kind == "succeeded" and not o.billable and a.cost("email.inbox", {}, RawProviderResponse(200, body, 10)) == (0, "estimated")
    fresh = {**body, "_existed": False}
    assert a.classify("email.inbox", RawProviderResponse(200, fresh, 10)).billable


@pytest.mark.parametrize("bad", [
    "rg-abc123xy-x/../../inboxes/rg-victim00-sales@agentmail.to",
    "rg-abc123xy-x%2F..%2F..%2Fother", "rg-abc123xy-main@agentmail.to?x", "rg-abc123xy-main@agentmail.to#f",
    "rg-abc123xy-a b", "..", ["rg-abc123xy-main@agentmail.to"],
])
def test_inbox_ids_that_could_change_the_upstream_path_are_rejected(bad):
    a = _adapter()
    Err = importlib.import_module("app.errors").ApiError
    for cap, payload in [("email.messages", {"inbox_id": bad}),
                         ("email.send", {"inbox_id": bad, "to": "a@b.co", "subject": "s", "text": "x"})]:
        with pytest.raises(Err) as e:
            a.validate_input(cap, payload)
        assert e.value.code == "invalid_request", (cap, bad)


@pytest.mark.parametrize("bad", ["../../rg-victim00-sales@agentmail.to/messages/send?", "msg_1/reply", "..", "m%2F1", "a b", ["msg_1"]])
def test_reply_ids_that_could_change_the_upstream_path_are_rejected(bad):
    a = _adapter()
    Err = importlib.import_module("app.errors").ApiError
    with pytest.raises(Err) as e:
        a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "a@b.co", "text": "x", "in_reply_to": bad})
    assert e.value.code == "invalid_request"
    ok = a.validate_input("email.send", {"inbox_id": "rg-abc123xy-main@agentmail.to", "to": "a@b.co", "text": "x",
                                         "in_reply_to": "  msg_abc-123@agentmail.to "})
    assert ok["in_reply_to"] == "msg_abc-123@agentmail.to"


def test_inboxes_lists_the_registry_for_free():
    am = _fresh()
    store = _Store()
    a = am.AgentMailAdapter(0)
    a.context = {"organization_id": "org_ABC123xyz", "resources": store}
    assert a.validate_input("email.inboxes", {}) == {}
    assert a.quote("email.inboxes", {}).price_micro == 0
    empty = a.execute("email.inboxes", {}, None)
    assert empty.status_code == 200 and empty.payload["count"] == 0 and "domain.register" in empty.payload["next_step"]
    o = a.classify("email.inboxes", empty)
    assert o.kind == "succeeded" and not o.billable and a.cost("email.inboxes", {}, empty) == (0, "estimated")
    store.put("domain", "mail.example.com", "dom_1", {"status": "PENDING"})
    assert "not verified" in a.execute("email.inboxes", {}, None).payload["next_step"]
    store.put("domain", "mail.example.com", "dom_1", {"status": "VERIFIED"})
    assert a.execute("email.inboxes", {}, None).payload["next_step"].startswith("No inbox yet")
    store.put("inbox", "jordan@mail.example.com", "jordan@mail.example.com", {"domain": "mail.example.com", "display_name": "Jordan"})
    out = a.normalize("email.inboxes", a.execute("email.inboxes", {}, None))
    assert out["count"] == 1 and out["inboxes"][0]["inbox_id"] == "jordan@mail.example.com"
    assert out["inboxes"][0]["display_name"] == "Jordan" and out["domains"][0]["verified"] is True
    assert out["next_step"].startswith("Send from")


def test_inbox_listing_route_and_sandbox_capability(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    r = client.get("/v1/email/inboxes", headers=headers).json()
    assert r["inboxes"] == [] and r["domains"] == [] and "domain.register" in r["next_step"]
    ex = importlib.import_module("app.executor")
    db = importlib.import_module("app.db").SessionLocal()
    try:
        store = ex.ResourceStore(db, signed_up["org"], "agentmail")
        store.put("domain", "getacme.com", "dom_1", {"status": "VERIFIED"})
        store.put("inbox", "alex@getacme.com", "alex@getacme.com", {"domain": "getacme.com", "display_name": "Alex"})
    finally:
        db.close()
    r = client.get("/v1/email/inboxes", headers=headers).json()
    assert r["count"] == 1 and r["inboxes"][0]["address"] == "alex@getacme.com" and r["domains"][0]["verified"] is True
    other = client.post("/v1/dev/signup", json={"email": "other@example.com", "organization_name": "Other"}).json()
    r2 = client.get("/v1/email/inboxes", headers={"Authorization": f"Bearer {other['api_key']}"}).json()
    assert r2["count"] == 0
    assert r2["registered_domains"] == []
    run = client.post("/v1/run", json={"capability": "email.inboxes", "input": {}}, headers=headers).json()
    assert run["status"] == "succeeded" and run["result"]["simulated"] is True and run["billing"]["charged"] == "0"


def test_sending_accounts_include_purchased_domains_without_email_setup(signed_up):
    client, headers = signed_up["client"], signed_up["headers"]
    ex = importlib.import_module("app.executor")
    db = importlib.import_module("app.db").SessionLocal()
    try:
        ex.ResourceStore(db, signed_up["org"], "namecom").put(
            "registered_domain", "tryfindugc.com", "order_123",
            {"expires": "2027-09-22T14:58:40Z", "paid": 19.485})
    finally:
        db.close()
    result = client.get("/v1/email/inboxes", headers=headers).json()
    assert result["registered_domains"] == [{"domain": "tryfindugc.com", "expires_at": "2027-09-22T14:58:40Z"}]
    assert result["domains"] == [] and result["inboxes"] == []
    assert "You own a domain" in result["next_step"]
    other = client.post("/v1/dev/signup", json={"email": "domain-other@example.com", "organization_name": "Other"}).json()
    result = client.get("/v1/email/inboxes", headers={"Authorization": "Bearer " + other["api_key"]}).json()
    assert result["registered_domains"] == []








def test_inbox_rename_is_scoped_free_and_updates_the_registry(monkeypatch):
    am = _fresh()
    Err = importlib.import_module("app.errors").ApiError
    store = _Store()
    a = am.AgentMailAdapter(0)
    a.context = {"organization_id": "org_ABC123xyz", "resources": store}
    with pytest.raises(Err) as e:
        a.validate_input("email.inbox", {"inbox_id": "alex@getacme.com", "display_name": "Alex"})
    assert e.value.code == "forbidden"
    store.put("inbox", "alex@getacme.com", "alex@getacme.com", {"domain": "getacme.com", "display_name": "Alex"})
    with pytest.raises(Err) as e:
        a.validate_input("email.inbox", {"inbox_id": "alex@getacme.com", "display_name": "  "})
    assert e.value.code == "invalid_request" and "display_name" in e.value.message
    ok = a.validate_input("email.inbox", {"inbox_id": "Alex@GetAcme.com", "display_name": " Alex Rivera "})
    assert ok == {"inbox_id": "alex@getacme.com", "display_name": "Alex Rivera", "_op": "rename"}
    assert a.quote("email.inbox", ok).price_micro == 0
    calls = []
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    class _R:
        status_code = 200
        text = content = "{}"
        def json(self):
            return {"inbox_id": "alex@getacme.com", "email": "alex@getacme.com", "display_name": "Alex Rivera",
                    "created_at": now, "updated_at": now}

    def fake_patch(url, json=None, headers=None, timeout=None):
        calls.append((url, json))
        return _R()

    monkeypatch.setattr(am.httpx, "patch", fake_patch)
    monkeypatch.setattr(am, "get_settings", lambda: type("S", (), {"agentmail_api_key": "k"})())
    r = a.execute("email.inbox", ok, None)
    assert calls == [(f"{am.API_BASE}/inboxes/alex@getacme.com", {"display_name": "Alex Rivera"})]
    assert r.payload["_renamed"] is True
    assert store.get("inbox", "alex@getacme.com")["meta"] == {"domain": "getacme.com", "display_name": "Alex Rivera"}
    o = a.classify("email.inbox", r)
    assert o.kind == "succeeded" and not o.billable and o.detail == "renamed"
    assert a.cost("email.inbox", ok, r) == (0, "estimated")
    out = a.normalize("email.inbox", r)
    assert out["renamed"] is True and out["created"] is False and out["display_name"] == "Alex Rivera"
    with pytest.raises(Err):
        a.validate_input("email.inbox", {"display_name": "Alex"})


def _domain_body(status="VERIFIED", root=None, record_status="VALID"):
    body = {"domain_id": "dom_1", "domain": "getacme.com", "status": status, "_created": False, "_setup": {},
            "records": [{"type": "TXT", "name": "mail.getacme.com", "value": "v=spf1 include:amazonses.com -all", "status": record_status},
                        {"type": "MX", "name": "mail.getacme.com", "value": "feedback-smtp.us-east-1.amazonses.com",
                         "priority": 10, "status": record_status}]}
    if root != "absent":
        body["_root_spf"] = root
    return RawProviderResponse(200, body, 10)


def test_email_domain_lists_a_root_spf_record_only_when_the_domain_has_none():
    a = _adapter()
    out = a.normalize("email.domain", _domain_body(root=[]))
    root = [r for r in out["records"] if r["name"] == "getacme.com"]
    assert root == [{"type": "TXT", "name": "getacme.com", "value": "v=spf1 include:amazonses.com ~all", "priority": None,
                     "status": "MISSING", "required": False, "reason": root[0]["reason"]}]
    assert all(r["required"] for r in out["records"] if r["name"] != "getacme.com")
    assert out["root_spf"] == {"checked": True, "present": False, "records": []}
    assert out["next_step"].startswith("Verified.") and "root SPF record" in out["next_step"]
    google = a.normalize("email.domain", _domain_body(root=["v=spf1 include:_spf.google.com ~all"]))
    assert [r["name"] for r in google["records"]] == ["mail.getacme.com", "mail.getacme.com"]
    assert google["root_spf"]["present"] is True and "root SPF" not in google["next_step"]
    for root in (None, "absent"):
        out = a.normalize("email.domain", _domain_body(root=root))
        assert len(out["records"]) == 2 and "root SPF" not in out["next_step"]
    pending = a.normalize("email.domain", _domain_body(status="PENDING", root=[]))
    assert pending["next_step"].startswith("Every record resolves")


def test_root_spf_lookup_reads_only_spf_and_tells_a_miss_from_a_dns_failure(monkeypatch):
    import dns.exception
    import dns.resolver

    from app.adapters import routergrowth

    class Rr:
        def __init__(self, *parts):
            self.strings = [p.encode() for p in parts]

    outcomes = {"spf.example.com": [Rr("google-site-verification=x"), Rr("v=spf1 include:amazon", "ses.com ~all")],
                "none.example.com": dns.resolver.NoAnswer(), "gone.example.com": dns.resolver.NXDOMAIN(),
                "slow.example.com": dns.exception.Timeout()}

    class Resolver:
        def resolve(self, name, kind):
            assert kind == "TXT"
            answer = outcomes[name]
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(routergrowth, "_resolver", lambda: Resolver())
    am = _fresh()
    assert am.root_spf("spf.example.com") == ["v=spf1 include:amazonses.com ~all"]
    assert am.root_spf("none.example.com") == [] and am.root_spf("gone.example.com") == []
    assert am.root_spf("slow.example.com") is None


WARM_IN = "Hey Alex,\n\n    Aziza\n    Dare and Sons\n\n    31312 Murphy Lakes Suite 540, 29r5#FH2\n    Wizashire, MA 36551-5219\n"
WARM_OUT = "Hey Lizzie,\n\n    Alex\n    Larkin-Bogan PLC\n\n    784 Rutherford Center Apt. 327, JBJS#smM\n    South Berta, SD 99629-1930\n\n\n"
OTHER_TAG = "Hey Alex,\n\n    Neha\n    Some Co\n\n    12 Main Street, Unit#123\n    Town, NY 10001\n"
COLD = "hey volodymyr, want in? see room#123 at the event, ticket abcd#456.\n\njordan\n\nFounder, RouterGrowth\nAltria LLC, 1309 Coffeen Avenue STE 1200, Sheridan, WY 82801, USA"
WARMED = "alex@getacme.com"


class _WarmStore:
    def __init__(self, warmups): self.warmups = warmups
    def for_provider(self, provider): return self if provider == "mailivery" else None
    def get(self, kind, name): return self.warmups.get(name) if kind == "warmup" else {"name": name, "external_id": name, "meta": {}}
    def find_by_external_id(self, kind, ext): return None


def _warm_adapter(warmups):
    a = _fresh().AgentMailAdapter(0)
    a.context = {"organization_id": "org_ABC123xyz", "resources": _WarmStore(warmups)}
    return a


def _wire_inbox(monkeypatch, texts, failing=()):
    import httpx

    calls = []

    def get(url, **kwargs):
        path = url.split("/messages", 1)[1]
        calls.append(path)
        if not path:
            return httpx.Response(200, json={"count": len(texts), "messages": [
                {"message_id": m, "labels": l, "preview": t[:20]} for m, (l, t) in texts.items()]})
        mid = path.lstrip("/")
        if mid in failing:
            return httpx.Response(429, json={"message": "slow down"})
        return httpx.Response(200, json={"message_id": mid, "labels": texts[mid][0], "text": texts[mid][1]})

    monkeypatch.setattr(_fresh().httpx, "get", get)
    return calls


def test_warmup_signature_tells_warmup_from_real_mail():
    am = _fresh()
    assert am.is_warmup_mail(WARM_IN, False, "#FH2") is True
    assert am.is_warmup_mail(WARM_OUT, True, "#FH2") is True
    assert am.is_warmup_mail(WARM_IN.replace("\n", "\r\n"), False, "#FH2") is True
    assert am.is_warmup_mail(OTHER_TAG, False, "#FH2") is False
    assert am.is_warmup_mail(COLD, True, "#FH2") is False
    assert am.is_warmup_mail("", True, "#FH2") is False
    assert am.is_warmup_mail(None, False, "#FH2") is False
    assert am.is_warmup_mail(WARM_IN, False, "") is False
    assert am.is_warmup_mail(WARM_OUT, True, "") is True


def test_listing_flags_warmup_mail_on_a_warming_inbox(monkeypatch):
    a = _warm_adapter({WARMED: {"external_id": "126", "meta": {"filter_id": "#FH2"}}})
    _wire_inbox(monkeypatch, {"in1": (["received"], WARM_IN), "out1": (["sent"], WARM_OUT), "in2": (["received"], OTHER_TAG),
                              "cold": (["sent"], COLD), "blank": (["received"], "")})
    r = a.execute("email.messages", a.validate_input("email.messages", {"inbox_id": WARMED}), None)
    flags = {m["message_id"]: m["warmup"] for m in a.normalize("email.messages", r)["messages"]}
    assert flags == {"in1": True, "out1": True, "in2": False, "cold": False, "blank": False}
    assert a.classify("email.messages", r).billable is True


def test_listing_reads_nothing_more_on_an_inbox_that_is_not_warming(monkeypatch):
    a = _warm_adapter({})
    calls = _wire_inbox(monkeypatch, {"in1": (["received"], WARM_IN)})
    r = a.execute("email.messages", a.validate_input("email.messages", {"inbox_id": WARMED}), None)
    assert a.normalize("email.messages", r)["messages"][0]["warmup"] is False
    assert calls == [""]


def test_a_message_that_cannot_be_read_is_unknown_not_real(monkeypatch):
    a = _warm_adapter({WARMED: {"external_id": "126", "meta": {"filter_id": "#FH2"}}})
    _wire_inbox(monkeypatch, {"in1": (["received"], WARM_IN), "in2": (["received"], WARM_IN)}, failing={"in1"})
    r = a.execute("email.messages", a.validate_input("email.messages", {"inbox_id": WARMED}), None)
    flags = {m["message_id"]: m["warmup"] for m in a.normalize("email.messages", r)["messages"]}
    assert flags == {"in1": None, "in2": True}


def test_one_message_in_full_is_flagged_without_a_second_read(monkeypatch):
    a = _warm_adapter({WARMED: {"external_id": "126", "meta": {"filter_id": "#FH2"}}})
    calls = _wire_inbox(monkeypatch, {"in1": (["received"], WARM_IN)})
    r = a.execute("email.messages", a.validate_input("email.messages", {"inbox_id": WARMED, "message_id": "in1"}), None)
    row = a.normalize("email.messages", r)["messages"][0]
    assert row["warmup"] is True and row["text"] == WARM_IN and calls == ["/in1"]


def _wire_listing(monkeypatch, senders, page_size_cap=100):
    import httpx

    inbox = [{"message_id": f"m{i}", "from": s, "labels": ["received"], "preview": "hi"} for i, s in enumerate(senders)]
    calls = []

    def get(url, **kwargs):
        params = httpx.Request("GET", url, params=kwargs["params"]).url.params
        calls.append(params)
        wanted = [v.lower() for v in params.get_list("from")]
        rows = [m for m in inbox if all(v in m["from"].lower() for v in wanted)]
        start, size = int(params.get("page_token") or 0), min(int(params["limit"]), page_size_cap)
        body = {"messages": rows[start:start + size], "count": len(rows[start:start + size])}
        if start + size < len(rows):
            body["next_page_token"] = str(start + size)
        return httpx.Response(200, json=body)

    monkeypatch.setattr(_fresh().httpx, "get", get)
    return calls


def _read(a, **filters):
    r = a.execute("email.messages", a.validate_input("email.messages", {"inbox_id": WARMED, **filters}), None)
    return r, a.normalize("email.messages", r)


def test_one_from_value_is_agentmails_own_filter(monkeypatch):
    a = _warm_adapter({})
    calls = _wire_listing(monkeypatch, ["Sam <sam@acme.com>", "mailer-daemon@amazonses.com", "kim@other.co"])
    r, out = _read(a, **{"from": ["Mailer-Daemon"]})
    assert [m["from"] for m in out["messages"]] == ["mailer-daemon@amazonses.com"] and out["count"] == 1
    assert len(calls) == 1 and calls[0].get_list("from") == ["Mailer-Daemon"] and calls[0]["limit"] == "20"
    assert a.classify("email.messages", r).kind == "succeeded"


def test_several_from_values_mean_any_of_them(monkeypatch):
    a = _warm_adapter({})
    calls = _wire_listing(monkeypatch, ["Sam <sam@acme.com>", "MAILER-DAEMON@amazonses.com", "kim@other.co"])
    r, out = _read(a, **{"from": ["mailer-daemon", "postmaster", "nobody@else.co"], "labels": ["received"]})
    assert [m["message_id"] for m in out["messages"]] == ["m1"] and out["count"] == 1 and out["next_page_token"] == ""
    assert a.classify("email.messages", r).kind == "succeeded"
    assert len(calls) == 1 and "from" not in calls[0] and calls[0].get_list("labels") == ["received"]
    _, both = _read(a, **{"from": ["SAM@acme.com", "Kim@"]})
    assert [m["message_id"] for m in both["messages"]] == ["m0", "m2"]


def test_several_from_values_with_no_match_say_the_filter_missed(monkeypatch):
    a = _warm_adapter({})
    _wire_listing(monkeypatch, ["Sam <sam@acme.com>", "kim@other.co"])
    r, out = _read(a, **{"from": ["mailer-daemon", "postmaster"]})
    assert out["messages"] == [] and out["count"] == 0 and "note" not in out
    verdict = a.classify("email.messages", r)
    assert verdict.kind == "no_match" and "filters" in verdict.detail and "yet" not in verdict.detail
    plain = a.execute("email.messages", a.validate_input("email.messages", {"inbox_id": WARMED}), None)
    assert a.classify("email.messages", plain).kind == "succeeded"


def test_any_of_senders_pages_through_the_inbox_and_resumes_exactly(monkeypatch):
    a = _warm_adapter({})
    senders = ["kim@other.co"] * 250
    for i in (3, 120, 130, 240):
        senders[i] = "Sam <sam@acme.com>" if i % 2 else "postmaster@acme.com"
    calls = _wire_listing(monkeypatch, senders)
    _, out = _read(a, **{"from": ["sam@", "postmaster"], "limit": 2})
    assert [m["message_id"] for m in out["messages"]] == ["m3", "m120"] and out["next_page_token"] == "121"
    assert [(c.get("page_token"), c["limit"]) for c in calls] == [(None, "100"), ("100", "100"), ("100", "21")]
    calls.clear()
    _, out = _read(a, **{"from": ["sam@", "postmaster"], "limit": 50})
    assert [m["message_id"] for m in out["messages"]] == ["m3", "m120", "m130", "m240"]
    assert out["next_page_token"] == "" and len(calls) == 3 and "note" not in out


def test_any_of_senders_stops_after_the_scan_cap_and_says_so(monkeypatch):
    am = _fresh()
    monkeypatch.setattr(am, "SCAN_PAGES", 2)
    a = _warm_adapter({})
    calls = _wire_listing(monkeypatch, ["kim@other.co"] * 250 + ["postmaster@acme.com"])
    r, out = _read(a, **{"from": ["mailer-daemon", "postmaster"]})
    assert len(calls) == 2 and out["messages"] == [] and out["next_page_token"] == "200"
    assert "newest 200 messages" in out["note"]
    verdict = a.classify("email.messages", r)
    assert verdict.kind == "no_match" and "newest 200 messages" in verdict.detail and "older mail was not read" in verdict.detail


def test_from_schema_says_any_of():
    from app.catalog import CAPABILITIES
    text = CAPABILITIES["email.messages"]["input_schema"]["properties"]["from"]["description"]
    assert "any of" in text and chr(8212) not in text
