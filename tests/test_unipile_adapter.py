
import importlib

import pytest

from app.adapters.base import RawProviderResponse
from app.catalog import effective_status, provider_status

pytestmark = pytest.mark.usefixtures("reference_rate")



@pytest.fixture(autouse=True)
def _on_a_plan(request, monkeypatch):
    if "plan_gate" in request.node.name:
        return
    if "client" in request.fixturenames:
        request.getfixturevalue("client")
    monkeypatch.setattr(importlib.import_module("app.ops.linkedin"), "on_plan", lambda db, organization_id: True)

class _Store:
    def __init__(self):
        self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]


def _mod():
    return importlib.import_module("app.adapters.unipile")


def _adapter(org="org_ABC123xyz", accounts=()):
    a = _mod().UnipileAdapter(0)
    store = _Store()
    for label, ext in accounts:
        store.put("linkedin_account", label, ext, {"status": "OK"})
    a.context = {"organization_id": org, "resources": store}
    return a




def test_validate_resolves_and_enforces_ownership():
    Err = importlib.import_module("app.errors").ApiError
    a = _adapter(accounts=[("main", "acc_1")])
    ok = a.validate_input("linkedin.invite", {"profile_url": "https://www.linkedin.com/in/alex-r", "message": "hi"})
    assert ok["account_id"] == "acc_1" and ok["identifier"] == "alex-r"
    assert a.validate_input("linkedin.profile", {"provider_id": "ACoAAA1", "account_id": "main"})["account_id"] == "acc_1"
    with pytest.raises(Err) as e:
        a.validate_input("linkedin.profile", {"provider_id": "ACoAAA1", "account_id": "acc_other"})
    assert e.value.code == "forbidden"
    with pytest.raises(Err) as e:
        a.validate_input("linkedin.invite", {"profile_url": "https://www.linkedin.com/in/alex-r", "message": "x" * 201})
    assert "200" in e.value.message and "300 with Premium" in e.value.message
    a.validate_input("linkedin.invite", {"profile_url": "https://www.linkedin.com/in/alex-r", "message": "x" * 200})
    premium = _adapter(accounts=[("main", "acc_1")])
    premium.context["resources"].put("linkedin_account", "main", "acc_1", {"status": "OK", "premium": ["SALES_NAVIGATOR"]})
    premium.validate_input("linkedin.invite", {"profile_url": "https://www.linkedin.com/in/alex-r", "message": "x" * 300})
    with pytest.raises(Err):
        premium.validate_input("linkedin.invite", {"profile_url": "https://www.linkedin.com/in/alex-r", "message": "x" * 301})
    with pytest.raises(Err):
        a.validate_input("linkedin.message", {"text": "hello"})
    with pytest.raises(Err):
        a.validate_input("linkedin.message", {"text": "hello", "provider_id": "ACo1", "inmail": True})
    with pytest.raises(Err):
        a.validate_input("linkedin.search", {"api": "recruiter", "keywords": "x"})
    assert a.validate_input("linkedin.search", {"keywords": "growth", "limit": 500})["limit"] == 100
    none = _adapter()
    with pytest.raises(Err) as e:
        none.validate_input("linkedin.profile", {"provider_id": "ACo1"})
    assert "linkedin.account" in e.value.message
    two = _adapter(accounts=[("a", "acc_a"), ("b", "acc_b")])
    with pytest.raises(Err) as e:
        two.validate_input("linkedin.messages", {})
    assert "2 LinkedIn accounts" in e.value.message
    assert a.validate_input("linkedin.account", {"name": "Sales Team"})["name"] == "sales-team"


@pytest.mark.parametrize("chat_id", ["", "chat_1"])
@pytest.mark.parametrize("after, expected", [
    ("2026-09-04T13:17:00Z", "2026-09-04T13:17:00.000Z"),
    ("2026-09-04T14:17:00+01:00", "2026-09-04T13:17:00.000Z"),
    ("2026-09-04T13:17:00.123456Z", "2026-09-04T13:17:00.123Z"),
    ("2026-09-04T13:17:00.123Z", "2026-09-04T13:17:00.123Z"),
])
def test_inbox_timestamp_wire_format(monkeypatch, chat_id, after, expected):
    import httpx
    a = _adapter(accounts=[("main", "acc_1")])
    calls = []

    def fake(method, url, **kw):
        request = httpx.Request(method, url, **kw)
        calls.append(request)
        body = {"id": "chat_1", "account_id": "acc_1"} if request.url.path.endswith("/chats/chat_1") else {"items": []}
        return httpx.Response(200, json=body, request=request)

    monkeypatch.setattr(_mod(), "send", fake)
    monkeypatch.setattr(_mod().get_settings(), "unipile_dsn", "https://unipile.example")
    payload = a.validate_input("linkedin.messages", {
        "account_id": "acc_1", "after": after, "limit": 100, "chat_id": chat_id,
    })
    a.execute("linkedin.messages", payload, None)
    reads = [c for c in calls if not c.url.path.endswith("/attendees")]
    assert len(reads) == (2 if chat_id else 1)
    assert reads[-1].url.params["after"] == expected
    assert reads[-1].url.path == ("/api/v1/chats/chat_1/messages" if chat_id else "/api/v1/chats")
    if not chat_id:
        assert reads[0].url.params["account_id"] == "acc_1"


@pytest.mark.parametrize("after", ["yesterday", "2026-09-04", "2026-09-04T13:17:00", "2026-02-30T13:17:00Z", 123, True])
def test_inbox_rejects_invalid_timestamp_before_provider_call(after):
    a = _adapter(accounts=[("main", "acc_1")])
    with pytest.raises(importlib.import_module("app.errors").ApiError) as exc:
        a.validate_input("linkedin.messages", {"after": after})
    assert exc.value.code == "invalid_request"
    assert "after" in exc.value.message


@pytest.mark.parametrize("account_id", [["acc_1"], ["acc_1", "acc_other"], {}, 123])
def test_account_id_type_error_is_not_ownership_error(account_id):
    a = _adapter(accounts=[("main", "acc_1")])
    with pytest.raises(importlib.import_module("app.errors").ApiError) as exc:
        a.validate_input("linkedin.messages", {"account_id": account_id})
    assert exc.value.code == "invalid_request"
    assert "string" in exc.value.message


def test_account_flow_issues_link_then_adopts(monkeypatch):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/accounts") and method == "GET":
            return R(200, {"object": "AccountList", "items": [
                {"id": "acc_9", "name": _mod().hosted_name("org_ABC123xyz", "main"), "type": "LINKEDIN", "created_at": "2026-09-04T10:00:00Z",
                 "sources": [{"id": "s", "status": "OK"}],
                 "connection_params": {"im": {"username": "g@x.co", "publicIdentifier": "jordan", "premiumFeatures": []}}}], "cursor": None})
        if url.endswith("/hosted/accounts/link"):
            return R(201, {"object": "HostedAuthUrl", "url": "https://account.unipile.com/x"})
        raise AssertionError(url)
    monkeypatch.setattr(m, "send", fake)

    a = _adapter()
    p = a.validate_input("linkedin.account", {"name": "sales"})
    resp = a.execute("linkedin.account", p, None)
    assert resp.status_code == 201 and resp.payload["url"]
    req = calls[-1][2]["json"]
    assert req["type"] == "create" and req["providers"] == ["LINKEDIN"]
    assert req["name"] == m.hosted_name("org_ABC123xyz", "sales")
    assert req["api_url"] == "https://api8.unipile.com:13851"
    assert req["notify_url"].endswith("/v1/webhooks/unipile/" + m.notify_signature(req["name"]))
    o = a.classify("linkedin.account", resp)
    assert o.kind == "succeeded" and not o.billable
    out = a.normalize("linkedin.account", resp)
    assert out["connected"] is False and out["connect_url"] and "signs in" in out["next_step"]
    assert a.cost("linkedin.account", p, resp) == (0, "estimated")
    pending = a.context["resources"].get("linkedin_account", "sales")
    assert pending["external_id"] == m.PENDING + req["name"]
    Err = importlib.import_module("app.errors").ApiError
    with pytest.raises(Err) as e:
        a.validate_input("linkedin.messages", {})
    assert "nobody has finished connecting" in e.value.message

    p = a.validate_input("linkedin.account", {"name": "main"})
    resp = a.execute("linkedin.account", p, None)
    assert resp.status_code == 200 and resp.payload["_created"] is True
    assert not a.classify("linkedin.account", resp).billable
    assert a.cost("linkedin.account", p, resp) == (0, "estimated")
    out = a.normalize("linkedin.account", resp)
    assert out["connected"] and out["account_id"] == "acc_9" and out["public_identifier"] == "jordan"
    assert a.context["resources"].get("linkedin_account", "main")["external_id"] == "acc_9"
    assert a.validate_input("linkedin.messages", {})["account_id"] == "acc_9"


def test_chat_text_is_sent_as_the_recipient_reads_it():
    a = _adapter(accounts=[("main", "acc_1")])
    who = {"profile_url": "https://www.linkedin.com/in/alex-r"}
    assert a.validate_input("linkedin.invite", {**who, "message": "Goodstart and now C&amp;K"})["message"] == "Goodstart and now C&K"
    assert a.validate_input("linkedin.invite", {**who, "message": "R&D at AT&T"})["message"] == "R&D at AT&T"
    a.validate_input("linkedin.invite", {**who, "message": "&amp;" * 200})
    sent = a.validate_input("linkedin.message", {**who, "text": "I&#39;m in &lt;3", "subject": "Q&amp;A", "inmail": True})
    assert sent["text"] == "I'm in <3" and sent["subject"] == "Q&A"
    link = "Pick a slot: https://cal.com/x?month=10&region=au&copy=1&notify=yes"
    assert a.validate_input("linkedin.message", {**who, "text": link})["text"] == link




ACT = "7332661864792854528"
POST_URL = f"https://www.linkedin.com/posts/jane-doe_gtm-agents-activity-{ACT}-AbCd?utm_source=share"


def test_post_ref_reads_every_form_of_a_post():
    m = _mod()
    assert m.post_ref(POST_URL) == ACT
    assert m.post_ref(f"https://www.linkedin.com/feed/update/urn:li:activity:{ACT}/") == ACT
    assert m.post_ref(f"https://www.linkedin.com/feed/update/urn%3Ali%3Aactivity%3A{ACT}") == ACT
    assert m.post_ref(ACT) == ACT and m.post_ref(f"urn:li:activity:{ACT}") == ACT
    assert m.post_ref("urn:li:ugcPost:7332661864792854999") == "urn:li:ugcPost:7332661864792854999"
    assert m.post_ref("https://www.linkedin.com/feed/update/urn:li:share:7332661864792854000/") == "urn:li:share:7332661864792854000"
    for nothing in ("https://www.linkedin.com/in/jane-doe/", "", None, "123", "a post about GTM"):
        assert m.post_ref(nothing) == ""


def test_comment_validation():
    Err = importlib.import_module("app.errors").ApiError
    a = _adapter(accounts=[("main", "acc_1")])
    ok = a.validate_input("linkedin.comment", {"post_id": ACT, "text": "  Agreed, C&amp;K  "})
    assert ok["post_ref"] == ACT and ok["text"] == "Agreed, C&K" and ok["comment_id"] == "" and ok["account_id"] == "acc_1"
    for bad in ({"text": "hi"}, {"post_url": "https://www.linkedin.com/in/jane-doe/", "text": "hi"},
                {"post_url": POST_URL, "text": "  "}, {"post_url": POST_URL, "text": "x" * 1251},
                {"post_url": POST_URL, "text": "hi", "comment_id": "../x"}):
        with pytest.raises(Err) as e:
            a.validate_input("linkedin.comment", bad)
        assert e.value.code == "invalid_request"
    assert len(a.validate_input("linkedin.comment", {"post_url": POST_URL, "text": "x" * 1250})["text"]) == 1250




def test_inmail_goes_through_the_product_that_holds_the_credits(monkeypatch):
    m = _mod()
    Err = importlib.import_module("app.errors").ApiError
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        api = (kw.get("params") or {}).get("linkedin_api")
        if "/users/alex-r" in url:
            return R(200, {"provider_id": "ACoAAA1", "public_identifier": "alex-r"})
        if "/users/ACoAAA1" in url and api == "recruiter":
            return R(200, {"provider_id": "AEMAAA1"})
        if "/users/ACoAAA1" in url and api == "sales_navigator":
            return R(403, {"type": "errors/feature_not_subscribed", "detail": "Feature not subscribed"})
        if url.endswith("/chats"):
            return R(201, {"object": "ChatStarted", "chat_id": "chat_1", "message_id": "msg_1"})
        if url.endswith("/linkedin/inmail_balance"):
            if kw["params"]["account_id"] == "acc_2":
                return R(500, {"detail": "boom"})
            return R(200, {"object": "LinkedinInmailBalance", "premium": 0, "recruiter": 28, "sales_navigator": None})
        if "/accounts/" in url:
            return R(200, _account(url.rsplit("/", 1)[-1], "sam-l"))
        raise AssertionError(url)
    monkeypatch.setattr(m, "send", fake)
    a = _adapter(accounts=[("sam", "acc_1")])
    who = {"profile_url": "https://www.linkedin.com/in/alex-r", "text": "hello", "subject": "A search"}

    for bad in ({**who, "api": "lite"}, {"profile_url": who["profile_url"], "text": "hello", "api": "recruiter"}):
        with pytest.raises(Err):
            a.validate_input("linkedin.message", bad)
    assert a.validate_input("linkedin.message", {"chat_id": "chat_1", "text": "hi", "api": "recruiter"})["api"] == "recruiter"

    p = a.validate_input("linkedin.message", {**who, "api": "Recruiter"})
    resp = a.execute("linkedin.message", p, None)
    assert [(u.rsplit("/", 1)[-1], (kw.get("params") or {}).get("linkedin_api")) for _, u, kw in calls] == [
        ("alex-r", None), ("ACoAAA1", "recruiter"), ("chats", None)]
    fields = dict((k, v[1]) for k, v in calls[-1][2]["files"])
    assert fields == {"account_id": "acc_1", "attendees_ids": "AEMAAA1", "text": "hello", "subject": "A search", "linkedin[api]": "recruiter"}
    assert a.classify("linkedin.message", resp).billable and a.normalize("linkedin.message", resp)["provider_id"] == "AEMAAA1"

    calls.clear()
    a.execute("linkedin.message", a.validate_input("linkedin.message", {"provider_id": "AEMAAA9", "text": "hi", "subject": "s", "api": "recruiter"}), None)
    assert len(calls) == 1 and dict((k, v[1]) for k, v in calls[0][2]["files"])["attendees_ids"] == "AEMAAA9"

    calls.clear()
    a.execute("linkedin.message", a.validate_input("linkedin.message", {**who, "inmail": True}), None)
    fields = dict((k, v[1]) for k, v in calls[-1][2]["files"])
    assert fields["linkedin[api]"] == "classic" and fields["linkedin[inmail]"] == "true" and fields["attendees_ids"] == "ACoAAA1"

    calls.clear()
    resp = a.execute("linkedin.message", a.validate_input("linkedin.message", {**who, "api": "sales_navigator"}), None)
    o = a.classify("linkedin.message", resp)
    assert not any(u.endswith("/chats") for _, u, _ in calls)
    assert o.kind == "provider_error" and not o.billable and "no Sales Navigator subscription" in o.detail and "inmail_credits" in o.detail
    dry = RawProviderResponse(422, {"type": "errors/insufficient_credits", "detail": "insufficient credits", "_api": "classic"}, 5)
    o = a.classify("linkedin.message", dry)
    assert o.kind == "provider_error" and not o.billable and "no Premium InMail credits" in o.detail and "api (classic, recruiter" in o.detail
    assert "Recruiter InMail credits" in a.classify("linkedin.message", RawProviderResponse(422, {**dry.payload, "_api": "recruiter"}, 5)).detail

    a.context["resources"].put("linkedin_account", "second", "acc_2", {"status": "OK"})
    assert a.validate_input("linkedin.accounts", {"inmail_credits": True}) == {"inmail_credits": True}
    calls.clear()
    plain_listing = a.normalize("linkedin.accounts", a.execute("linkedin.accounts", {}, None))
    assert not any("inmail_balance" in u for _, u, _ in calls) and "inmail_credits" not in plain_listing["accounts"][0]
    resp = a.execute("linkedin.accounts", {"inmail_credits": True}, None)
    by_name = {r["name"]: r for r in a.normalize("linkedin.accounts", resp)["accounts"]}
    assert by_name["sam"]["inmail_credits"] == {"classic": 0, "recruiter": 28, "sales_navigator": None}
    assert by_name["second"]["inmail_credits"] is None
    assert not a.classify("linkedin.accounts", resp).billable


def test_detail_keeps_both_ends_of_a_schema_error():
    m = _mod()
    long = "One or more request parameters are invalid or missing.\n" + '{"schema":' + "x" * 2000 + ',"instancePath":"/location/0","message":"must be string"}'
    d = m._detail({"detail": long})
    assert d.startswith("One or more request parameters") and d.endswith('"message":"must be string"}') and len(d) < 520
    assert m._detail({"detail": "short"}) == "short"


def test_search_sends_ids_as_numeric_strings_and_drops_unmatched_names(monkeypatch):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/linkedin/search/parameters"):
            q = kw["params"]
            assert q["account_id"] == "acc_1" and q["limit"] == 1
            table = {("LOCATION", "London"): [{"object": "LinkedinSearchParameter", "title": "London Area, United Kingdom", "id": 90009496}],
                     ("LOCATION", "Atlantis"): [],
                     ("COMPANY", "Stripe"): [{"title": "Stripe", "id": "2135371"}]}
            return R(200, {"object": "LinkedinSearchParametersList", "items": table[(q["type"], q["keywords"])]})
        if url.endswith("/linkedin/search"):
            return R(200, {"object": "LinkedinSearch", "items": [{"type": "PEOPLE", "id": "ACo1", "public_identifier": "p1",
                                                                  "name": "P One", "network_distance": "DISTANCE_2"}], "cursor": None})
        raise AssertionError(url)
    monkeypatch.setattr(m, "send", fake)
    a = _adapter(accounts=[("main", "acc_1")])

    p = a.validate_input("linkedin.search", {"keywords": "head of growth fintech", "location": ["London", 102277331],
                                             "company": "Stripe", "limit": 5})
    resp = a.execute("linkedin.search", p, None)
    method, url, kw = calls[-1]
    assert method == "POST" and url.endswith("/linkedin/search") and kw["params"] == {"account_id": "acc_1", "limit": 5}
    assert kw["json"] == {"api": "classic", "category": "people", "keywords": "head of growth fintech",
                          "location": ["90009496", "102277331"], "company": ["2135371"]}
    assert all(isinstance(x, str) for x in kw["json"]["location"])
    out = a.normalize("linkedin.search", resp)
    assert out["people"][0]["provider_id"] == "ACo1" and "note" not in out and "dropped_filters" not in out

    p = a.validate_input("linkedin.search", {"keywords": "growth", "location": "London", "api": "sales_navigator", "limit": 5})
    a.execute("linkedin.search", p, None)
    assert calls[-1][2]["json"]["location"] == {"include": ["90009496"]}

    p = a.validate_input("linkedin.search", {"keywords": "growth", "location": ["Atlantis"], "limit": 5})
    resp = a.execute("linkedin.search", p, None)
    assert "location" not in calls[-1][2]["json"]
    assert a.classify("linkedin.search", resp).billable
    out = a.normalize("linkedin.search", resp)
    assert out["dropped_filters"] == {"location": ["Atlantis"]} and "Atlantis" in out["note"] and out["people"]


def test_classify_limits_and_misses():
    a = _adapter(accounts=[("main", "acc_1")])
    dup = RawProviderResponse(422, {"type": "errors/already_invited_recently", "title": "Pending invitation"}, 5)
    o = a.classify("linkedin.invite", dup)
    assert o.kind == "no_match" and not o.billable and "already_invited_recently" in o.detail
    cap = RawProviderResponse(422, {"type": "errors/limit_exceeded", "detail": "weekly limit"}, 5)
    throttled = a.classify("linkedin.invite", cap)
    assert throttled.kind == "provider_rate_limited" and "minutes apart" in throttled.detail
    assert "minutes apart" not in a.classify("linkedin.message", cap).detail
    noted = RawProviderResponse(429, {"detail": "You have reached a temporary provider limit.", "_noted": True, "_premium": False}, 5)
    o = a.classify("linkedin.invite", noted)
    assert o.kind == "provider_rate_limited" and "5 invitations with a note a month" in o.detail and "without `message`" in o.detail
    assert "minutes apart" not in o.detail
    premium = RawProviderResponse(429, {"detail": "limit", "_noted": True, "_premium": True}, 5)
    assert "minutes apart" in a.classify("linkedin.invite", premium).detail
    bare = RawProviderResponse(429, {"detail": "limit", "_noted": False, "_premium": False}, 5)
    assert "minutes apart" in a.classify("linkedin.invite", bare).detail
    resend = RawProviderResponse(422, {"type": "errors/cannot_resend_yet", "detail": "Cannot resend yet"}, 5)
    o = a.classify("linkedin.invite", resend)
    assert o.kind == "no_match" and not o.billable and "cannot_resend_yet" in o.detail and "skip" in o.detail
    assert a.classify("linkedin.message", resend).kind == "provider_error"
    long_note = RawProviderResponse(400, {"type": "errors/invalid_parameters", "detail": "The provided content exceeds the character limit."}, 5)
    o = a.classify("linkedin.invite", long_note)
    assert o.kind == "provider_error" and not o.billable and "200 characters without Premium" in o.detail
    assert a.classify("linkedin.search", RawProviderResponse(429, {}, 5)).kind == "provider_rate_limited"
    dead = RawProviderResponse(401, {"type": "errors/disconnected_account"}, 5)
    assert "reconnect" in a.classify("linkedin.message", dead).detail
    assert a.classify("linkedin.profile", RawProviderResponse(404, {"detail": "no"}, 5)).kind == "no_match"
    assert a.cost("linkedin.invite", {}, dup) == (0, "estimated")

    search = RawProviderResponse(200, {"items": [{"type": "PEOPLE", "id": "ACo1", "public_identifier": "p1", "name": "P One",
                                                  "headline": "CTO", "location": "Paris", "network_distance": "DISTANCE_2",
                                                  "profile_url": "https://www.linkedin.com/in/p1"}], "cursor": "c2"}, 5)
    assert a.classify("linkedin.search", search).billable
    out = a.normalize("linkedin.search", search)
    assert out["people"][0] == {"provider_id": "ACo1", "public_identifier": "p1", "profile_url": "https://www.linkedin.com/in/p1",
                                "name": "P One", "headline": "CTO", "location": "Paris", "degree": 2} and out["cursor"] == "c2"
    assert a.classify("linkedin.search", RawProviderResponse(200, {"items": []}, 5)).kind == "no_match"

    profile = RawProviderResponse(200, {"provider_id": "ACo1", "public_identifier": "p1", "first_name": "P", "last_name": "One",
                                        "headline": "CTO", "network_distance": "FIRST_DEGREE",
                                        "work_experience": [{"company": "Acme", "position": "CTO", "start": "2020", "end": None}]}, 5)
    out = a.normalize("linkedin.profile", profile)
    assert out["connected"] is True and out["name"] == "P One" and out["work_experience"][0]["current"] is True

    chats = RawProviderResponse(200, {"items": [{"id": "chat_1", "name": "P One", "attendee_provider_id": "ACo1", "unread_count": 1,
                                                 "timestamp": "2026-09-04T10:00:00Z"}], "cursor": None}, 5)
    assert a.classify("linkedin.messages", chats).billable
    assert a.normalize("linkedin.messages", chats)["chats"][0]["unread_count"] == 1
    thread = RawProviderResponse(200, {"_chat_id": "chat_1", "items": [{"id": "m1", "text": "yes", "is_sender": 0, "sender_id": "ACo1"}]}, 5)
    out = a.normalize("linkedin.messages", thread)
    assert out["chat_id"] == "chat_1" and out["messages"][0]["sent_by_me"] is False



def _session(client, email="dev@example.com"):
    client.post("/v1/dev/signup", json={"email": email, "organization_name": "Acme"})
    sent = client.post("/v1/auth/request-code", json={"email": email})
    verified = client.post("/v1/auth/verify-code", json={"email": email, "code": sent.json()["dev_code"]})
    return {"Authorization": f"Bearer {verified.json()['session_token']}"}


def _wire(client, monkeypatch, responses):
    import app.adapters.unipile as m
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(get_settings(), "unipile_api_key", "k")

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    seen = []

    def fake(method, url, **kw):
        seen.append((method, url, kw))
        if method == "GET" and url.endswith("/accounts/acc_9"):
            return R(200, {"id": "acc_9", "name": "Jordan Rivera", "type": "LINKEDIN",
                           "sources": [{"status": "OK"}]})
        for suffix, (code, body) in responses.items():
            if url.endswith(suffix):
                return R(code, body)
        return R(200, {})
    monkeypatch.setattr(m, "send", fake)
    return seen




def test_webhook_adopts_an_account_that_is_still_syncing(client, monkeypatch):
    import time

    import app.adapters.unipile as m
    headers = _session(client)
    seen = _wire(client, monkeypatch, {"/hosted/accounts/link": (201, {"url": "https://account.unipile.com/x"}),
                                       "/accounts/acc_slow": (200, {"id": "acc_slow", "name": "Sam Lee", "type": "LINKEDIN",
                                                                    "sources": [{"status": "CONNECTING"}]}),
                                       "/accounts": (200, {"items": []})})
    monkeypatch.setattr(time, "sleep", lambda s: None)
    client.post("/v1/linkedin/accounts", headers=headers, json={"name": "sam"})
    hosted = seen[-1][2]["json"]["name"]
    hook = client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                       json={"status": "CREATION_SUCCESS", "account_id": "acc_slow", "name": hosted})
    assert hook.status_code == 200 and hook.json()["applied"] is True
    row = client.get("/v1/linkedin/accounts", headers=headers).json()["items"][0]
    assert row["account_id"] == "acc_slow" and row["status"] == "CONNECTING"


def test_webhook_that_cannot_reach_unipile_is_finished_by_the_next_call(client, monkeypatch):
    import app.adapters.unipile as m
    headers = _session(client)
    responses = {"/hosted/accounts/link": (201, {"url": "https://account.unipile.com/x"}),
                 "/accounts/acc_late": (503, {"detail": "temporarily unavailable"}),
                 "/accounts": (200, {"items": []})}
    seen = _wire(client, monkeypatch, responses)
    client.post("/v1/linkedin/accounts", headers=headers, json={"name": "sam"})
    hosted = seen[-1][2]["json"]["name"]
    hook = client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                       json={"status": "CREATION_SUCCESS", "account_id": "acc_late", "name": hosted})
    assert hook.status_code == 200 and hook.json() == {"applied": False, "deferred": True}
    assert client.get("/v1/linkedin/accounts", headers=headers).json()["items"][0]["status"] == "PENDING"

    responses["/accounts/acc_late"] = (200, {"id": "acc_late", "name": "Sam Lee", "type": "LINKEDIN",
                                             "sources": [{"status": "OK"}]})
    links = sum(1 for call in seen if call[1].endswith("/hosted/accounts/link"))
    r = client.post("/v1/linkedin/accounts", headers=headers, json={"name": "sam"})
    assert r.status_code == 200 and r.json()["connected"] is True and r.json()["account_id"] == "acc_late"
    assert sum(1 for call in seen if call[1].endswith("/hosted/accounts/link")) == links


def test_connect_rejects_external_return_url(client, monkeypatch):
    headers = _session(client)
    _wire(client, monkeypatch, {})
    r = client.post("/v1/linkedin/accounts", headers=headers,
                    json={"name": "main", "return_url": "https://evil.example/phish"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"


def test_disconnect_releases_the_seat_and_stops_the_charge(client, monkeypatch):
    import app.adapters.unipile as m
    headers = _session(client)
    seen = _wire(client, monkeypatch, {"/hosted/accounts/link": (201, {"url": "https://account.unipile.com/x"}),
                                       "/accounts": (200, {"items": []})})
    client.post("/v1/linkedin/accounts", headers=headers, json={"name": "main"})
    hosted = seen[-1][2]["json"]["name"]
    client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                json={"status": "CREATION_SUCCESS", "account_id": "acc_9", "name": hosted})

    r = client.delete("/v1/linkedin/accounts/main", headers=headers)
    assert r.status_code == 200 and r.json()["disconnected"] is True
    assert ("DELETE", "https://api8.unipile.com:13851/api/v1/accounts/acc_9") == seen[-1][:2]
    assert client.get("/v1/linkedin/accounts", headers=headers).json()["items"] == []
    assert client.delete("/v1/linkedin/accounts/main", headers=headers).status_code == 400


def test_disconnect_keeps_local_record_when_upstream_release_fails(client, monkeypatch):
    import app.adapters.unipile as m
    headers = _session(client)
    seen = _wire(client, monkeypatch, {"/hosted/accounts/link": (201, {"url": "https://account.unipile.com/x"}),
                                       "/accounts/acc_9": (503, {"detail": "temporarily unavailable"}),
                                       "/accounts": (200, {"items": []})})
    client.post("/v1/linkedin/accounts", headers=headers, json={"name": "main"})
    hosted = seen[-1][2]["json"]["name"]
    client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                json={"status": "CREATION_SUCCESS", "account_id": "acc_9", "name": hosted})
    original = m.send
    def fail_delete(method, url, **kw):
        if method == "DELETE":
            class R:
                status_code, content, text = 503, b"x", ""
                def json(self): return {"detail": "temporarily unavailable"}
            return R()
        return original(method, url, **kw)
    monkeypatch.setattr(m, "send", fail_delete)
    r = client.delete("/v1/linkedin/accounts/main", headers=headers)
    assert r.status_code == 502 and r.json()["error"]["code"] == "provider_error"
    assert client.get("/v1/linkedin/accounts", headers=headers).json()["items"][0]["account_id"] == "acc_9"




def _unipile_account(account_id, status="OK", person="someone"):
    return {"id": account_id, "name": "Someone", "type": "LINKEDIN", "sources": [{"status": status}],
            "connection_params": {"im": {"publicIdentifier": person}}}


def _connected_seat(client, monkeypatch, account_id="acc_7"):
    import app.adapters.unipile as m
    from app import billing
    from app.db import SessionLocal

    headers = _session(client)
    routes = {"/hosted/accounts/link": (201, {"url": "https://account.unipile.com/x"}), "/accounts": (200, {"items": []}),
              f"/accounts/{account_id}": (200, _unipile_account(account_id))}
    seen = _wire(client, monkeypatch, routes)
    client.post("/v1/linkedin/accounts", headers=headers, json={"name": "main"})
    hosted = seen[-1][2]["json"]["name"]
    org_id = client.get("/v1/auth/whoami", headers=headers).json()["organization"]["id"]
    with SessionLocal() as db:
        billing.credit(db, billing.get_or_create_wallet(db, org_id).id, 50_000_000, "topup", note="test")
    client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                json={"status": "CREATION_SUCCESS", "account_id": account_id, "name": hosted})
    return headers, routes, seen, org_id


def _seat(db, account_id="acc_7"):
    from app.models import OrganizationResource
    return db.query(OrganizationResource).filter_by(external_id=account_id).populate_existing().one()


def _expire_the_month(db, account_id="acc_7"):
    from datetime import datetime, timedelta, timezone
    row = _seat(db, account_id)
    row.meta = {**row.meta, "charged_through": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()}
    db.commit()








def test_a_call_on_a_dropped_login_names_the_account_and_the_call_that_reconnects_it(monkeypatch):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def answer(code, kind):
        monkeypatch.setattr(m, "send", lambda method, url, **kw: R(code, {"type": f"errors/{kind}"}))

    a = _adapter(accounts=[("alex", "acc_a"), ("rme", "acc_r")])

    def classified(capability, body):
        return a.classify(capability, a.execute(capability, a.validate_input(capability, body), None))

    answer(401, "disconnected_account")
    profile = "https://www.linkedin.com/in/someone"
    for capability, body in (("linkedin.invite", {"account_id": "rme", "profile_url": profile}),
                             ("linkedin.message", {"account_id": "rme", "profile_url": profile, "text": "hi"}),
                             ("linkedin.messages", {"account_id": "rme"})):
        o = classified(capability, body)
        assert o.kind == "provider_error" and not o.billable
        assert 'linkedin.account with name "rme"' in o.detail and "inside the paid month" in o.detail and "new name" in o.detail

    a.context["resources"].put("linkedin_account", "rme", "acc_r", {"status": "CREDENTIALS"})
    answer(401, "invalid_credentials")
    assert 'with name "rme"' in classified("linkedin.messages", {"account_id": "rme"}).detail

    answer(403, "account_restricted")
    assert "reconnect" not in classified("linkedin.messages", {"account_id": "alex"}).detail


def test_status_refresh_keeps_what_is_recorded_when_unipile_does_not_answer(client, monkeypatch):
    import httpx
    import app.adapters.unipile as m
    from app.db import SessionLocal
    from app.ops import linkedin as ops

    _, routes, _, _ = _connected_seat(client, monkeypatch)
    with SessionLocal() as db:
        for answer in ((500, {}), (429, {}), (200, {})):
            routes["/accounts/acc_7"] = answer
            assert ops.refresh_statuses(db) == [] and _seat(db).meta["status"] == "OK"

        def down(method, url, **kw):
            raise httpx.ConnectError("no route")
        monkeypatch.setattr(m, "send", down)
        assert ops.refresh_statuses(db) == [] and _seat(db).meta["status"] == "OK"


def test_status_refresh_asks_nothing_about_pending_links_and_keeps_a_clock_written_meanwhile(client, monkeypatch):
    import app.adapters.unipile as m
    from app.db import SessionLocal
    from app.ops import linkedin as ops

    headers, routes, seen, _ = _connected_seat(client, monkeypatch)
    client.post("/v1/linkedin/accounts", headers=headers, json={"name": "later"})
    real_send = m.send

    def charge_meanwhile(method, url, **kw):
        with SessionLocal() as other:
            row = _seat(other)
            row.meta = {**row.meta, "charged_through": "2099-01-01T00:00:00+00:00"}
            other.commit()
        return real_send(method, url, **kw)
    routes["/accounts/acc_7"] = (404, {})
    monkeypatch.setattr(m, "send", charge_meanwhile)
    seen[:] = []
    with SessionLocal() as db:
        assert [r["account"] for r in ops.refresh_statuses(db)] == ["main"]
        assert len(seen) == 1 and seen[0][1].endswith("/accounts/acc_7")
        assert _seat(db).meta["charged_through"].startswith("2099") and _seat(db).meta["status"] == "DISCONNECTED"


def test_account_without_a_name_gives_a_dropped_login_its_reconnect_link(monkeypatch):
    calls = _unipile_fake(monkeypatch, {"acc_g": {**_account("acc_g", "jordan-r"), "sources": [{"status": "CREDENTIALS"}]}})
    a = _adapter(accounts=[("jordan", "acc_g")])
    res = a.context["resources"]
    res.put("linkedin_account", "jordan", "acc_g", {"status": "CREDENTIALS"})
    resp = a.execute("linkedin.account", a.validate_input("linkedin.account", {}), None)
    assert resp.status_code == 200
    links = [kw["json"] for method, url, kw in calls if url.endswith("/hosted/accounts/link")]
    assert [link["reconnect_account"] for link in links] == ["acc_g"]
    assert res.get("linkedin_account", "main") is None

    res.put("linkedin_account", "jordan", "acc_g", {"status": "DISCONNECTED"})
    a.execute("linkedin.account", a.validate_input("linkedin.account", {}), None)
    assert str(res.get("linkedin_account", "main")["external_id"]).startswith("pending:")






@pytest.mark.parametrize("bad", ["..", ".", "../messages", "chat_1/messages", "a?account_id=x", "a#f", "a%2Fb", "a b", "", ["chat_1"]])
def test_ids_that_could_change_the_upstream_path_are_rejected(bad):
    Err = importlib.import_module("app.errors").ApiError
    a = _adapter(accounts=[("main", "acc_1")])
    for cap, payload in [("linkedin.messages", {"chat_id": bad}), ("linkedin.message", {"chat_id": bad, "text": "hi"}),
                         ("linkedin.profile", {"provider_id": bad}), ("linkedin.invite", {"provider_id": bad})]:
        if bad in ("", ["chat_1"]) and cap in ("linkedin.messages",):
            continue
        with pytest.raises(Err) as e:
            a.validate_input(cap, payload)
        assert e.value.code == "invalid_request", (cap, bad)
    ok = a.validate_input("linkedin.messages", {"chat_id": "kyP0JImXVEmZE2Yq8BZlkQ"})
    assert ok["chat_id"] == "kyP0JImXVEmZE2Yq8BZlkQ"
    assert a.validate_input("linkedin.profile", {"profile_url": "https://www.linkedin.com/in/josé-garcía-1a2b/"})["identifier"] == "josé-garcía-1a2b"


def test_chat_ownership_is_checked_against_unipile(monkeypatch):
    m = _mod()
    Err = importlib.import_module("app.errors").ApiError
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://unipile.example")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    chats = {"chat_theirs": {"id": "chat_theirs", "account_id": "acc_victim"},
             "chat_ours": {"id": "chat_ours", "account_id": "acc_2"},
             "chat_orphan": {"id": "chat_orphan"}}

    def fake(method, url, **kw):
        calls.append((method, url))
        tail = url.rsplit("/chats/", 1)[-1]
        if tail in chats:
            return R(200, chats[tail])
        if tail.endswith("/messages"):
            return R(200, {"items": [{"id": "m1", "text": "yes"}], "message_id": "msg_9"})
        return R(404, {"type": "errors/not_found"})
    monkeypatch.setattr(m, "send", fake)
    a = _adapter(accounts=[("main", "acc_1"), ("second", "acc_2"), ("new", m.PENDING + "rg-x-new")])

    for cap, payload in [("linkedin.messages", {"account_id": "acc_1", "chat_id": "chat_theirs"}),
                         ("linkedin.message", {"account_id": "acc_1", "chat_id": "chat_theirs", "text": "hi"}),
                         ("linkedin.messages", {"account_id": "acc_1", "chat_id": "chat_orphan"})]:
        calls.clear()
        with pytest.raises(Err) as e:
            a.execute(cap, a.validate_input(cap, payload), None)
        assert e.value.code == "forbidden"
        assert calls == [("GET", f"https://unipile.example/api/v1/chats/{payload['chat_id']}")]

    calls.clear()
    p = a.validate_input("linkedin.message", {"account_id": "acc_1", "chat_id": "chat_ours", "text": "following up"})
    resp = a.execute("linkedin.message", p, None)
    assert resp.status_code == 200 and [c[0] for c in calls] == ["GET", "POST"]
    resp = a.execute("linkedin.messages", a.validate_input("linkedin.messages", {"account_id": "acc_1", "chat_id": "chat_ours"}), None)
    assert a.normalize("linkedin.messages", resp)["messages"][0]["text"] == "yes"
    resp = a.execute("linkedin.messages", a.validate_input("linkedin.messages", {"account_id": "acc_1", "chat_id": "chat_nope"}), None)
    assert resp.status_code == 404 and a.classify("linkedin.messages", resp).kind == "no_match"


def _unipile_fake(monkeypatch, accounts: dict):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        ext = url.rsplit("/accounts/", 1)[-1]
        if method == "GET" and "/accounts/" in url and ext in accounts:
            body = accounts[ext]
            return R(body, {"type": "errors/resource_not_found"}) if isinstance(body, int) else R(200, body)
        if url.endswith("/accounts") and method == "GET":
            return R(200, {"object": "AccountList", "items": [], "cursor": None})
        if url.endswith("/hosted/accounts/link"):
            return R(201, {"object": "HostedAuthUrl", "url": "https://account.unipile.com/x"})
        raise AssertionError(url)
    monkeypatch.setattr(m, "send", fake)
    return calls


def _account(ext, public, status="OK"):
    return {"id": ext, "name": "Jordan R.", "type": "LINKEDIN", "created_at": "2026-09-04T10:26:42Z",
            "sources": [{"id": "s", "status": status}],
            "connection_params": {"im": {"username": "g@x.co", "publicIdentifier": public, "premiumFeatures": []}}}


def test_accounts_lists_every_account_with_live_status(monkeypatch):
    m = _mod()
    calls = _unipile_fake(monkeypatch, {"acc_g": _account("acc_g", "jordan-r"), "acc_s": _account("acc_s", "sales-bot", "CREDENTIALS"),
                                        "acc_gone": 404})
    a = _adapter(accounts=[("jordan", "acc_g"), ("sales", "acc_s"), ("old", "acc_gone")])
    a.context["resources"].put("linkedin_account", "main", m.PENDING + "rg-x-main",
                               {"status": "PENDING", "link_expires_at": "2020-01-01T00:00:00Z"})
    assert a.validate_input("linkedin.accounts", {"anything": 1}) == {}
    assert a.quote("linkedin.accounts", {}).price_micro == 0
    resp = a.execute("linkedin.accounts", {}, None)
    assert resp.status_code == 200
    assert sorted(u.rsplit("/", 1)[-1] for _, u, _ in calls) == ["acc_g", "acc_gone", "acc_s"]
    o = a.classify("linkedin.accounts", resp)
    assert o.kind == "succeeded" and not o.billable and a.cost("linkedin.accounts", {}, resp) == (0, "estimated")
    out = a.normalize("linkedin.accounts", resp)
    assert out["count"] == 1 and out["total"] == 4
    by_name = {r["name"]: r for r in out["accounts"]}
    assert out["accounts"][0]["name"] == "jordan"
    g = by_name["jordan"]
    assert g["connected"] and g["account_id"] == "acc_g" and g["public_identifier"] == "jordan-r"
    assert g["profile_url"] == "https://www.linkedin.com/in/jordan-r" and g["username"] == "g@x.co"
    assert by_name["sales"]["status"] == "CREDENTIALS" and not by_name["sales"]["connected"]
    assert by_name["old"]["status"] == "DISCONNECTED" and not by_name["old"]["connected"]
    assert by_name["main"]["status"] == "EXPIRED" and by_name["main"]["account_id"] == ""
    assert '"jordan"' in out["next_step"] and "account_id is omitted" in out["next_step"]
    assert a.context["resources"].get("linkedin_account", "sales")["meta"]["status"] == "CREDENTIALS"
    assert a.validate_input("linkedin.invite", {"profile_url": "https://www.linkedin.com/in/x", "account_id": "old"})["account_id"] == "acc_gone"

    empty = _adapter()
    out = empty.normalize("linkedin.accounts", empty.execute("linkedin.accounts", {}, None))
    assert out == {"accounts": [], "count": 0, "total": 0, "next_step": out["next_step"]} and "linkedin.account" in out["next_step"]
    assert a.classify("linkedin.accounts", empty.execute("linkedin.accounts", {}, None)).detail == "no connected account"


def test_account_without_a_name_reports_what_is_connected(monkeypatch):
    m = _mod()
    calls = _unipile_fake(monkeypatch, {"acc_g": _account("acc_g", "jordan-r")})
    a = _adapter(accounts=[("jordan", "acc_g")])
    p = a.validate_input("linkedin.account", {})
    assert p["name"] == "main" and p["_named"] is False
    resp = a.execute("linkedin.account", p, None)
    assert resp.status_code == 200 and not any(u.endswith("/hosted/accounts/link") for _, u, _ in calls)
    out = a.normalize("linkedin.account", resp)
    assert out["connected"] and out["name"] == "jordan" and out["account_id"] == "acc_g"
    assert out["profile_url"] == "https://www.linkedin.com/in/jordan-r"
    assert out["count"] == 1 and [r["name"] for r in out["accounts"]] == ["jordan"]
    assert a.context["resources"].get("linkedin_account", "main") is None

    p = a.validate_input("linkedin.account", {"name": "main"})
    assert p["_named"] is True
    resp = a.execute("linkedin.account", p, None)
    assert resp.status_code == 201
    out = a.normalize("linkedin.account", resp)
    assert out["connect_url"] and out["status"] == "PENDING" and out["count"] == 1
    assert out["next_step"].startswith('This workspace already has 1 connected LinkedIn account(s): "jordan" (https://www.linkedin.com/in/jordan-r)')
    assert "second account" in out["next_step"]
    assert {r["name"]: r["status"] for r in out["accounts"]} == {"jordan": "OK", "main": "PENDING"}
    assert a.validate_input("linkedin.messages", {})["account_id"] == "acc_g"

    a.context["resources"].put("linkedin_account", "sales", "acc_s", {"status": "OK", "connected_at": "2026-09-08T00:00:00Z"})
    calls[:] = []
    out = a.normalize("linkedin.account", a.execute("linkedin.account", a.validate_input("linkedin.account", {}), None))
    assert out["name"] == "jordan" and out["count"] == 2 and 'account_id="jordan"' in out["next_step"]


def test_accounts_rest_twin_matches_the_capability(signed_up):
    import app.executor as ex
    client, headers = signed_up["client"], signed_up["headers"]
    db = importlib.import_module("app.db").SessionLocal()
    try:
        store = ex.ResourceStore(db, signed_up["org"], "unipile")
        store.put("linkedin_account", "jordan", "acc_9", {"status": "OK", "public_identifier": "jordan-r", "connected_at": "2026-09-04T10:26:42Z"})
        store.put("linkedin_account", "main", _mod().PENDING + "rg-x-main", {"status": "PENDING", "link_expires_at": "2020-01-01T00:00:00Z"})
    finally:
        db.close()
    r = client.get("/v1/linkedin/accounts", headers=headers).json()
    assert r["count"] == 1 and r["total"] == 2 and r["items"] == r["accounts"]
    assert r["items"][0]["name"] == "jordan" and r["items"][0]["profile_url"] == "https://www.linkedin.com/in/jordan-r"
    assert r["items"][1]["status"] == "EXPIRED" and '"jordan"' in r["next_step"]
    other = client.post("/v1/dev/signup", json={"email": "other@example.com", "organization_name": "Other"}).json()
    assert client.get("/v1/linkedin/accounts", headers={"Authorization": f"Bearer {other['api_key']}"}).json()["total"] == 0
    run = client.post("/v1/run", json={"capability": "linkedin.accounts", "input": {}}, headers=headers).json()
    assert run["status"] == "succeeded" and run["result"]["simulated"] is True and run["billing"]["charged"] == "0"


def test_chat_rows_the_list_leaves_blank_are_read_per_chat(monkeypatch):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append(url)
        if url.endswith("/chats"):
            return R(200, {"object": "ChatList", "cursor": None, "items": [
                {"id": "chat_1", "name": None, "attendee_provider_id": "ACoP1", "unread_count": 0,
                 "timestamp": "2026-11-25T16:32:05Z"},
                {"id": "chat_2", "name": None, "attendee_provider_id": "ACoP2", "unread_count": 0,
                 "timestamp": "2026-11-25T12:00:00Z", "last_message": {"text": "Thanks", "is_sender": 1}}]})
        if url.endswith("/chat_attendees"):
            return R(200, {"items": [{"provider_id": "ACoP2", "name": "Known Person"}]})
        if url.endswith("/chats/chat_1/attendees"):
            return R(200, {"items": [
                {"provider_id": "ACoME", "name": "Lois", "is_self": 1},
                {"provider_id": "ACoP1", "name": "Dea Saka Kurnia Putra", "picture_url": "https://media.licdn.com/dea.jpg",
                 "profile_url": "https://www.linkedin.com/in/dea", "specifics": {"occupation": "Founder"}}]})
        if url.endswith("/chats/chat_1/messages"):
            assert kw["params"] == {"limit": 1}
            return R(200, {"items": [{"id": "m9", "text": "Sure", "is_sender": False}]})
        raise AssertionError(url)

    monkeypatch.setattr(m, "send", fake)
    a = _adapter(accounts=[("lo-s", "acc_1")])
    resp = a.execute("linkedin.messages", a.validate_input("linkedin.messages", {"limit": 20}), None)
    rows = a.normalize("linkedin.messages", resp)["chats"]
    assert rows[0]["name"] == "Dea Saka Kurnia Putra" and rows[0]["picture_url"] == "https://media.licdn.com/dea.jpg"
    assert rows[0]["headline"] == "Founder" and rows[0]["last_message"] == "Sure" and rows[0]["last_from_me"] is False
    assert rows[1]["name"] == "Known Person" and rows[1]["last_from_me"] is True
    assert not any("/chats/chat_2/" in u for u in calls)


def test_inbox_listing_names_the_person_and_an_empty_unread_list_succeeds(monkeypatch):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/chats"):
            if kw["params"].get("unread") == "true":
                return R(200, {"object": "ChatList", "items": [], "cursor": None})
            return R(200, {"object": "ChatList", "items": [{"id": "chat_1", "name": None, "attendee_provider_id": "ACoP1",
                                                              "unread_count": 1, "timestamp": "2026-09-12T10:00:00Z",
                                                              "last_message": {"text": "Interesting", "is_sender": 0}}], "cursor": None})
        if url.endswith("/chat_attendees"):
            assert kw["params"] == {"account_id": "acc_1", "limit": 250}
            return R(200, {"object": "ChatAttendeeList", "items": [
                {"object": "ChatAttendee", "id": "a1", "provider_id": "ACoP1", "name": "Ravi Shah", "is_self": 0,
                 "profile_url": "https://www.linkedin.com/in/ravi-shah", "picture_url": "https://media.licdn.com/sid.jpg",
                 "specifics": {"occupation": "Head of Growth", "network_distance": "FIRST_DEGREE"}},
                {"object": "ChatAttendee", "id": "a0", "provider_id": "ACoME", "name": "Jordan", "is_self": 1}]})
        if url.endswith("/chats/chat_1"):
            return R(200, {"object": "Chat", "id": "chat_1", "account_id": "acc_1"})
        if url.endswith("/chats/chat_1/attendees"):
            return R(200, {"items": [{"provider_id": "ACoP1", "name": "Ravi Shah", "profile_url": "https://www.linkedin.com/in/ravi-shah"}]})
        if url.endswith("/chats/chat_1/messages"):
            return R(200, {"items": [{"id": "msg_1", "chat_id": "chat_1", "text": "Interesting, tell me more", "is_sender": False,
                                      "sender_id": "ACoP1", "seen": False, "timestamp": "2026-09-12T10:00:00Z"}], "cursor": None})
        raise AssertionError(url)
    monkeypatch.setattr(m, "send", fake)
    a = _adapter(accounts=[("main", "acc_1")])

    p = a.validate_input("linkedin.messages", {"limit": 20})
    resp = a.execute("linkedin.messages", p, None)
    assert a.classify("linkedin.messages", resp).billable
    row = a.normalize("linkedin.messages", resp)["chats"][0]
    assert row["name"] == "Ravi Shah" and row["profile_url"].endswith("/in/ravi-shah") and row["headline"] == "Head of Growth" and row["degree"] == 1
    assert row["picture_url"] == "https://media.licdn.com/sid.jpg" and row["last_from_me"] is False

    p = a.validate_input("linkedin.messages", {"limit": 20, "unread": True})
    resp = a.execute("linkedin.messages", p, None)
    o = a.classify("linkedin.messages", resp)
    assert o.kind == "succeeded" and o.billable and a.normalize("linkedin.messages", resp)["chats"] == []
    assert not any(u.endswith("/chat_attendees") for _, u, _ in calls[-1:])

    p = a.validate_input("linkedin.messages", {"chat_id": "chat_1", "limit": 20})
    resp = a.execute("linkedin.messages", p, None)
    msg = a.normalize("linkedin.messages", resp)["messages"][0]
    assert msg["sender_name"] == "Ravi Shah" and msg["sender_profile_url"].endswith("/in/ravi-shah") and not msg["sent_by_me"]




def _ig_adapter(org="org_ABC123xyz", accounts=(), linkedin=()):
    a = _mod().UnipileAdapter(0)
    store = _Store()
    for label, ext in accounts:
        store.put("instagram_account", label, ext, {"status": "OK"})
    for label, ext in linkedin:
        store.put("linkedin_account", label, ext, {"status": "OK"})
    a.context = {"organization_id": org, "resources": store}
    return a




def test_profile_without_an_account_points_to_person_enrich():
    Err = importlib.import_module("app.errors").ApiError
    m = _mod()
    none = _adapter()
    with pytest.raises(Err) as e:
        none.validate_input("linkedin.profile", {"profile_url": "https://www.linkedin.com/in/someone"})
    assert e.value.code == "invalid_request" and "No LinkedIn account connected yet" in e.value.message
    assert "person.enrich" in e.value.message
    with pytest.raises(Err) as e:
        none.validate_input("linkedin.messages", {})
    assert "person.enrich" not in e.value.message
    pending = _adapter()
    pending.context["resources"].put("linkedin_account", "acme", m.PENDING + "rg-x-acme", {"status": "PENDING"})
    for account_id in (None, "acme"):
        with pytest.raises(Err) as e:
            pending.validate_input("linkedin.profile", {"profile_url": "https://www.linkedin.com/in/someone", "account_id": account_id})
        assert "connect" in e.value.message and "person.enrich" in e.value.message


def test_instagram_accounts_are_a_separate_registry_from_linkedin():
    Err = importlib.import_module("app.errors").ApiError
    a = _ig_adapter(accounts=[("studio", "ig_1")], linkedin=[("main", "li_1")])
    assert a.validate_input("instagram.profile", {"handle": "@atelier.nord"})["account_id"] == "ig_1"
    assert a.validate_input("linkedin.profile", {"provider_id": "ACoAAA1"})["account_id"] == "li_1"
    with pytest.raises(Err) as e:
        a.validate_input("instagram.profile", {"handle": "x", "account_id": "main"})
    assert e.value.code == "forbidden" and "instagram.account" in e.value.message
    none = _ig_adapter(linkedin=[("main", "li_1")])
    with pytest.raises(Err) as e:
        none.validate_input("instagram.messages", {})
    assert "No Instagram account connected yet" in e.value.message
    with pytest.raises(Err):
        a.validate_input("instagram.message", {"text": "hi"})
    with pytest.raises(Err):
        a.validate_input("instagram.message", {"handle": "x"})
    p = a.validate_input("instagram.message", {"messaging_id": "17841400000", "text": "hi"})
    assert p["messaging_id"] == "17841400000" and p["identifier"] == "" and p["chat_id"] == ""


def _ig_profile_body(**over):
    body = {"object": "UserProfile", "provider": "INSTAGRAM", "provider_id": "12345", "provider_messaging_id": "17841412345",
            "public_identifier": "atelier.nord", "full_name": "Atelier Nord", "biography": "Interior architecture studio, Lyon.",
            "category": "Interior Design Studio", "followers_count": 8100, "following_count": 420, "posts_count": 233,
            "profile_type": "BUSINESS", "is_verified": False, "is_private": False,
            "external_links": ["https://linktr.ee/ateliernord", "https://www.atelier-nord.fr"],
            "relationship_status": {"following": False, "followed_by": True, "has_sent_invitation": False, "has_received_invitation": False},
            "business": {"category": "Interior Design Studio", "address_street": "12 rue Auguste Comte", "address_city": "Lyon",
                         "address_zipcode": "69002", "phone_number": "+33 4 00 00 00 00", "email": "Hello@Atelier-Nord.fr"}}
    body.update(over)
    return body




def test_instagram_account_flow_uses_the_instagram_provider_and_registry(monkeypatch):
    m = _mod()
    calls = _unipile_fake(monkeypatch, {"ig_9": {**_account("ig_9", ""), "type": "INSTAGRAM",
                                                 "connection_params": {"im": {"username": "atelier.nord"}}},
                                        "li_1": _account("li_1", "main-person")})
    a = _ig_adapter(linkedin=[("main", "li_1")])
    p = a.validate_input("instagram.account", {"name": "Studio"})
    resp = a.execute("instagram.account", p, None)
    link_req = next(kw["json"] for _, u, kw in calls if u.endswith("/hosted/accounts/link"))
    assert link_req["providers"] == ["INSTAGRAM"] and link_req["name"].endswith("-ig-studio")
    out = a.normalize("instagram.account", resp)
    assert out["connect_url"] and out["status"] == "PENDING" and "Instagram" in out["next_step"] and "instagram.account" in out["next_step"]
    store = a.context["resources"]
    assert store.get("instagram_account", "studio")["external_id"] == m.PENDING + link_req["name"]
    assert store.list("linkedin_account") == [store.get("linkedin_account", "main")]

    original = m.send
    def with_listing(method, url, **kw):
        if url.endswith("/accounts") and method == "GET":
            class R:
                status_code, content, text = 200, b"x", ""
                def json(self): return {"items": [{**_account("ig_9", ""), "type": "INSTAGRAM", "name": link_req["name"],
                                                    "connection_params": {"im": {"username": "atelier.nord"}}}]}
            return R()
        return original(method, url, **kw)
    monkeypatch.setattr(m, "send", with_listing)
    out = a.normalize("instagram.account", a.execute("instagram.account", a.validate_input("instagram.account", {"name": "studio"}), None))
    assert out["connected"] and out["account_id"] == "ig_9" and out["public_identifier"] == "atelier.nord"
    assert out["profile_url"] == "https://www.instagram.com/atelier.nord/" and "instagram.message" in out["next_step"]
    assert "100 actions a day" in out["next_step"]
    listing = a.normalize("instagram.accounts", a.execute("instagram.accounts", {}, None))
    assert listing["count"] == 1 and listing["accounts"][0]["profile_url"] == "https://www.instagram.com/atelier.nord/"
    assert "instagram.profile, instagram.message and instagram.messages" in listing["next_step"]
    li = a.normalize("linkedin.accounts", a.execute("linkedin.accounts", {}, None))
    assert [r["name"] for r in li["accounts"]] == ["main"]


def test_instagram_rest_twins_and_webhook(client, monkeypatch):
    import app.adapters.unipile as m
    headers = _session(client)
    seen = _wire(client, monkeypatch, {"/hosted/accounts/link": (201, {"object": "HostedAuthUrl", "url": "https://account.unipile.com/ig"}),
                                       "/accounts/ig_9": (200, {"id": "ig_9", "name": "placeholder", "type": "INSTAGRAM", "sources": [{"status": "OK"}],
                                                                "connection_params": {"im": {"username": "atelier.nord"}}}),
                                       "/accounts": (200, {"items": []})})
    r = client.post("/v1/instagram/accounts", headers=headers, json={"name": "Studio"})
    assert r.status_code == 200, r.text
    assert r.json()["connect_url"] == "https://account.unipile.com/ig" and r.json()["connected"] is False
    req = seen[-1][2]["json"]
    assert req["providers"] == ["INSTAGRAM"] and req["name"].endswith("-ig-studio")
    hosted = req["name"]
    assert client.get("/v1/linkedin/accounts", headers=headers).json()["items"] == []
    listed = client.get("/v1/instagram/accounts", headers=headers).json()["items"]
    assert len(listed) == 1 and listed[0]["name"] == "studio" and listed[0]["status"] == "PENDING"

    _wire(client, monkeypatch, {"/accounts/li_evil": (200, {"id": "li_evil", "type": "LINKEDIN", "sources": [{"status": "OK"}]})})
    bad = client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                      json={"status": "CREATION_SUCCESS", "account_id": "li_evil", "name": hosted})
    assert bad.status_code == 400
    _wire(client, monkeypatch, {"/accounts/ig_9": (200, {"id": "ig_9", "name": "placeholder", "type": "INSTAGRAM", "sources": [{"status": "OK"}],
                                                          "connection_params": {"im": {"username": "atelier.nord"}}})})
    hook = client.post("/v1/webhooks/unipile/" + m.notify_signature(hosted),
                       json={"status": "CREATION_SUCCESS", "account_id": "ig_9", "name": hosted})
    assert hook.status_code == 200 and hook.json()["applied"] is True
    row = client.get("/v1/instagram/accounts", headers=headers).json()["items"][0]
    assert row["connected"] is True and row["account_id"] == "ig_9"
    assert row["profile_url"] == "https://www.instagram.com/atelier.nord/"

    r = client.delete("/v1/instagram/accounts/studio", headers=headers)
    assert r.status_code == 200 and r.json()["disconnected"] is True
    assert client.get("/v1/instagram/accounts", headers=headers).json()["items"] == []
    assert client.delete("/v1/linkedin/accounts/studio", headers=headers).status_code == 400


def test_invitations_sent_counts_headroom_against_the_caps(monkeypatch):
    from datetime import datetime, timedelta, timezone
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    report = m.UnipileAdapter._invitations_sent
    monkeypatch.setattr(m.UnipileAdapter, "_invitations_sent", staticmethod(lambda b, _now=None: report(b, now)))
    iso = lambda d: (now - d).isoformat().replace("+00:00", "Z")

    def inv(i, **kw):
        return {"object": "InvitationSent", "id": f"inv_{i}", "invited_user": f"Person {i}", "invited_user_id": f"ACo{i}",
                "invited_user_public_id": f"person-{i}", "invited_user_description": "Head of Growth", "date": "",
                "parsed_datetime": None, "invitation_text": "hi", **kw}

    page1 = [inv(1, parsed_datetime=iso(timedelta(hours=2))), inv(2, date="Sent today"),
             inv(3, parsed_datetime=iso(timedelta(days=3))), inv(4, date="Sent 2 weeks ago")]
    page2 = [inv(5, date="Sent yesterday"), inv(6, date="Sent recently")]
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        assert method == "GET" and url.endswith("/api/v1/users/invite/sent")
        assert 1 <= kw["params"]["limit"] <= 100
        if kw["params"].get("cursor") == "c2":
            return R(200, {"object": "InvitationList", "items": page2, "cursor": None})
        return R(200, {"object": "InvitationList", "items": page1, "cursor": "c2"})
    monkeypatch.setattr(m, "send", fake)

    a = _adapter(accounts=[("main", "acc_1")])
    p = a.validate_input("linkedin.invitations_sent", {"limit": 5})
    assert p == {"account_id": "acc_1"}
    assert a.quote("linkedin.invitations_sent", p).price_micro == 0
    resp = a.execute("linkedin.invitations_sent", p, None)
    assert [c[2]["params"] for c in calls] == [{"account_id": "acc_1", "limit": 100},
                                               {"account_id": "acc_1", "limit": 100, "cursor": "c2"}]
    o = a.classify("linkedin.invitations_sent", resp)
    assert o.kind == "succeeded" and not o.billable and o.detail == ""
    assert a.cost("linkedin.invitations_sent", p, resp) == (0, "estimated")
    out = a.normalize("linkedin.invitations_sent", resp)
    assert out["pending"] == 6 and out["complete"]
    assert out["last_24h"] == 3 and out["sent_today"] == 2 and out["last_7d"] == 4 and out["undated"] == 1
    assert out["resets_at"] == (now + timedelta(hours=12)).isoformat(timespec="seconds").replace("+00:00", "Z")
    assert out["daily_cap"] == 20 and out["remaining_today"] == 18 and out["remaining_this_week"] == 196
    assert [r["name"] for r in out["invitations"]][:2] == ["Person 2", "Person 1"]
    assert len(out["invitations"]) == 4 and out["invitations"][0]["profile_url"] == "https://www.linkedin.com/in/person-2"
    assert "at most 18" in out["next_step"] and "1 pending invitations carry no readable date" in out["next_step"]
    assert out["premium"] is False and out["noted_monthly_cap"] == 5 and out["noted_last_30d"] >= 4
    assert "5 invitations with a note a month" in out["next_step"] and "without `message`" in out["next_step"]

    a.context["resources"].rows[("linkedin_account", "main")]["created_at"] = now - timedelta(days=400)
    out = a.normalize("linkedin.invitations_sent", a.execute("linkedin.invitations_sent", p, None))
    assert out["daily_cap"] == 30 == m.DAILY_INVITES and out["remaining_today"] == 28
    assert "at most 28" in out["next_step"] and "30 a day" in out["next_step"]

    week = {"items": [inv(i, parsed_datetime=iso(timedelta(days=2))) for i in range(150)]
            + [inv(i, parsed_datetime=iso(timedelta(hours=1))) for i in range(60)], "_complete": True}
    out = a._invitations_sent(week, now)
    assert out["last_24h"] == 60 and out["sent_today"] == 60 and out["last_7d"] == 210 and out["remaining_today"] == 0
    assert "No headroom" in out["next_step"] and "starts again at 00:00 UTC" in out["next_step"]
    out = a._invitations_sent({"items": [inv(i, parsed_datetime=iso(timedelta(hours=13))) for i in range(30)],
                               "_complete": True, "_daily_cap": 30}, now)
    assert out["last_24h"] == 30 and out["sent_today"] == 0 and out["remaining_today"] == 30

    Err = importlib.import_module("app.errors").ApiError
    with pytest.raises(Err) as e:
        a.validate_input("linkedin.invitations_sent", {"account_id": "acc_other"})
    assert e.value.code == "forbidden"


def test_invitations_sent_keeps_a_partial_list_and_surfaces_errors(monkeypatch):
    m = _mod()
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    a = _adapter(accounts=[("main", "acc_1")])
    p = a.validate_input("linkedin.invitations_sent", {})
    monkeypatch.setattr(m, "send", lambda method, url, **kw: R(401, {"type": "errors/disconnected_account", "detail": "gone"}))
    resp = a.execute("linkedin.invitations_sent", p, None)
    assert resp.status_code == 401 and "reconnect" in a.classify("linkedin.invitations_sent", resp).detail
    monkeypatch.setattr(m, "send", lambda method, url, **kw: R(200, {"items": [{"id": "x", "date": "Sent today"}], "cursor": "more"}))
    resp = a.execute("linkedin.invitations_sent", p, None)
    assert resp.status_code == 200 and len(resp.payload["items"]) == m.SENT_PAGES
    assert a.classify("linkedin.invitations_sent", resp).detail.startswith("more pending")
    out = a.normalize("linkedin.invitations_sent", resp)
    assert not out["complete"] and f"only the first {m.SENT_PAGES} were read" in out["next_step"]


def test_sent_at_reads_linkedin_labels():
    from datetime import datetime, timedelta, timezone
    m = _mod()
    now = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc)
    assert m.sent_at({"parsed_datetime": "2026-09-13T12:00:00Z"}, now) == now - timedelta(days=1)
    assert m.sent_at({"parsed_datetime": "2026-09-13T12:00:00"}, now) == now - timedelta(days=1)
    assert m.sent_at({"date": "Sent 3 days ago"}, now) == now - timedelta(days=3)
    assert m.sent_at({"date": "Sent an hour ago"}, now) == now - timedelta(hours=1)
    assert m.sent_at({"date": "Sent 1 week ago"}, now) == now - timedelta(weeks=1)
    assert m.sent_at({"date": "Sent 2 months ago"}, now) == now - timedelta(days=60)
    assert m.sent_at({"date": "Sent today"}, now) == now
    assert m.sent_at({"date": "Sent a moment"}, now) is None
    assert m.sent_at({}, now) is None




def test_message_carries_image_attachments(monkeypatch):
    import base64
    m = _mod()
    att = importlib.import_module("app.attachments")
    Err = importlib.import_module("app.errors").ApiError
    monkeypatch.setattr(m.get_settings(), "unipile_dsn", "https://api8.unipile.com:13851")
    monkeypatch.setattr(m.get_settings(), "unipile_api_key", "k")
    calls = []

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        if url.endswith("/chats/chat_1"):
            return R(200, {"object": "Chat", "id": "chat_1", "account_id": "acc_1"})
        if url.endswith("/chats/chat_1/messages"):
            return R(201, {"object": "MessageSent", "message_id": "msg_2"})
        if url.endswith("/chats"):
            return R(201, {"object": "ChatStarted", "chat_id": "chat_9", "message_id": "msg_9"})
        raise AssertionError(url)
    monkeypatch.setattr(m, "send", fake)
    a = _adapter(accounts=[("main", "acc_1")])
    jpg = b"\xff\xd8\xff\xe0fake-jpeg"

    p = a.validate_input("linkedin.message", {"chat_id": "chat_1", "text": "wrote you one by hand",
                                              "attachments": [{"filename": "letter.jpg", "data_base64": base64.b64encode(jpg).decode()}]})
    a.execute("linkedin.message", p, None)
    parts = [v for k, v in calls[-1][2]["files"] if k == "attachments"]
    assert parts == [("letter.jpg", jpg, "image/jpeg")]
    assert dict((k, v[1]) for k, v in calls[-1][2]["files"] if k != "attachments") == {"account_id": "acc_1", "text": "wrote you one by hand"}

    class Stream:
        def __init__(self, code, body=b"", headers=None): self.status_code, self.body, self.headers = code, body, headers or {}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def iter_bytes(self): yield self.body
    hops = {"https://files.example.com/l": Stream(302, headers={"location": "/real.jpg"}),
            "https://files.example.com/real.jpg": Stream(200, jpg)}
    monkeypatch.setattr(att, "_public_host", lambda host: host == "files.example.com")
    real = att.content
    monkeypatch.setattr(att, "content", lambda item, get=None: real(item, get=lambda u: hops[u]))
    p = a.validate_input("linkedin.message", {"provider_id": "ACoAAA1", "text": "hi",
                                              "attachments": [{"filename": "letter.jpg", "url": "https://files.example.com/l"}]})
    a.execute("linkedin.message", p, None)
    assert calls[-1][1].endswith("/chats")
    assert [v for k, v in calls[-1][2]["files"] if k == "attachments"] == [("letter.jpg", jpg, "image/jpeg")]

    p = a.validate_input("linkedin.message", {"provider_id": "ACoAAA1", "text": "hi",
                                              "attachments": [{"filename": "x.jpg", "url": "https://intranet.example.org/x.jpg"}]})
    sent = len(calls)
    with pytest.raises(Err):
        a.execute("linkedin.message", p, None)
    assert len(calls) == sent
    with pytest.raises(Err):
        a.validate_input("linkedin.message", {"chat_id": "chat_1", "text": "x", "attachments": [{"filename": "a/b.jpg", "data_base64": "AA=="}]})




