
import importlib
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.adapters.base import RawProviderResponse

pytestmark = pytest.mark.usefixtures("reference_rate")

INBOX = "alex@getacme.com"


def _mod():
    return importlib.import_module("app.adapters.mailivery")


class _Store:

    def __init__(self, rows=None, provider="mailivery", elsewhere=None):
        self.rows = {} if rows is None else rows
        self.provider = provider
        self.elsewhere = set() if elsewhere is None else elsewhere

    def for_provider(self, provider): return _Store(self.rows, provider, self.elsewhere)
    def held_elsewhere(self, kind, ext): return (self.provider, kind, str(ext)) in self.elsewhere
    def get(self, kind, name): return self.rows.get((self.provider, kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (p, k, _), v in self.rows.items()
                                                           if p == self.provider and k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(self.provider, kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def everything(self, kind): return [v for (p, k, _), v in self.rows.items() if p == self.provider and k == kind]
    def list(self, kind): return [v for (p, k, _), v in self.rows.items() if p == self.provider and k == kind]
    def delete(self, kind, name): return self.rows.pop((self.provider, kind, name), None) is not None


def _adapter(store=None):
    store = store or _Store()
    mail = store.for_provider("agentmail")
    mail.put("inbox", INBOX, INBOX, {"domain": "getacme.com", "display_name": "Alex Rivera"})
    mail.put("inbox", "solo@getacme.com", "solo@getacme.com", {"domain": "getacme.com", "display_name": ""})
    mail.put("inbox", "rg-abc123xy-main@agentmail.to", "rg-abc123xy-main@agentmail.to", {})
    a = _mod().MailiveryAdapter(0)
    a.context = {"organization_id": "org_ABC123xyz", "resources": store}
    return a, store


def _warming(store, **meta):
    now = datetime.now(timezone.utc)
    base = {"inbox_id": INBOX, "key_id": "key_1", "emails_per_day": 20, "paid_per_day": 20, "ramp_up": "slow",
            "status": "active", "filter_id": "#FH2", "charged_through": (now + timedelta(days=15)).isoformat()}
    store.put("warmup", INBOX, "126", {**base, **meta})


def _wire(monkeypatch, routes):
    m = _mod()
    calls = []

    def request(method, url, **kw):
        path = url.replace(m.API_BASE, "mv:").replace(m.AGENTMAIL_BASE, "am:")
        calls.append((method, path, kw))
        route = routes.get((method, path))
        assert route is not None, f"unexpected call {method} {path}"
        if callable(route):
            code, body = route(kw)
        else:
            code, body = route.pop(0) if isinstance(route, list) and len(route) > 1 else (route[0] if isinstance(route, list) else route)
        return httpx.Response(code, json=body)

    monkeypatch.setattr(m.httpx, "request", request)
    return calls


def _Err():
    return importlib.import_module("app.errors").ApiError


POOL = ("GET", "mv:/account/limits")
MINT = ("POST", f"am:/inboxes/{INBOX}/api-keys")
KEYS = ("GET", f"am:/inboxes/{INBOX}/api-keys")
LIMITS_OK = (200, {"data": {"email_per_day": {"total": 200, "used": 0, "available": 200}}})
KEY_1 = (200, {"api_key": "am_secret_one", "api_key_id": "key_1", "prefix": "am_", "name": "mailivery-warmup"})






def test_only_the_workspaces_own_inboxes_on_its_own_domains_can_be_warmed():
    a, _ = _adapter()
    Err = _Err()
    with pytest.raises(Err) as e:
        a.validate_input("email.warmup", {"inbox_id": "someone@else.com"})
    assert e.value.code == "forbidden"
    with pytest.raises(Err) as e:
        a.validate_input("email.warmup", {"inbox_id": "rg-abc123xy-main@agentmail.to"})
    assert e.value.code == "invalid_request" and "agentmail.to" in e.value.message
    for bad in ("..", "../inboxes", "a/b", "a%2Fb", ""):
        with pytest.raises(Err):
            a.validate_input("email.warmup", {"inbox_id": bad})
    no_ctx = _mod().MailiveryAdapter(0)
    no_ctx.context = {}
    with pytest.raises(Err):
        no_ctx.validate_input("email.warmup", {"inbox_id": INBOX})


@pytest.mark.parametrize("field, value", [("action", "delete"), ("emails_per_day", 0), ("emails_per_day", 51),
                                          ("emails_per_day", "lots"), ("emails_per_day", True), ("emails_per_day", 2.5),
                                          ("ramp_up", "turbo"), ("timezone", "Mars/Olympus_Mons")])
def test_bad_settings_are_refused_before_any_call(field, value):
    a, _ = _adapter()
    with pytest.raises(_Err()) as e:
        a.validate_input("email.warmup", {"inbox_id": INBOX, field: value})
    assert e.value.code == "invalid_request"






def test_a_full_pool_refuses_before_any_key_is_minted(monkeypatch):
    a, store = _adapter()
    calls = _wire(monkeypatch, {POOL: (200, {"data": {"email_per_day": {"total": 200, "used": 190, "available": 10}}})})
    resp = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": INBOX}), None)
    assert resp.status_code == 409 and len(calls) == 1 and store.get("warmup", INBOX) is None
    o = a.classify("email.warmup", resp)
    assert o.kind == "provider_error" and not o.billable and "pool is full" in o.detail


def test_a_failed_start_deletes_the_campaign_and_revokes_the_key(monkeypatch):
    a, store = _adapter()
    calls = _wire(monkeypatch, {
        POOL: LIMITS_OK, MINT: KEY_1,
        ("POST", "mv:/campaigns/smtp"): (200, {"data": {"id": 126, "email": INBOX}}),
        ("PATCH", "mv:/campaigns/126/start-warmup"): (400, {"code": "VALIDATION_CREDENTIALS_ERROR", "success": False,
                                                            "errors": {"credentials": ["Smtp or Imap credentials are not valid"]}}),
        ("DELETE", "mv:/campaigns/126"): (200, {"code": "CAMPAIGN_DELETED"}),
        KEYS: (200, {"count": 2, "api_keys": [{"name": "mailivery-warmup", "api_key_id": "key_1"},
                                              {"name": "someone-else", "api_key_id": "key_x"}]}),
        ("DELETE", f"am:/inboxes/{INBOX}/api-keys/key_1"): (200, {}),
    })
    resp = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": INBOX}), None)
    assert ("DELETE", "mv:/campaigns/126") in [(c[0], c[1]) for c in calls]
    assert ("DELETE", f"am:/inboxes/{INBOX}/api-keys/key_x") not in [(c[0], c[1]) for c in calls]
    assert store.get("warmup", INBOX) is None
    o = a.classify("email.warmup", resp)
    assert o.kind == "provider_error" and not o.billable and "SMTP/IMAP" in o.detail


def test_a_timed_out_start_revokes_the_key(monkeypatch):
    m = _mod()
    a, store = _adapter()
    _wire(monkeypatch, {POOL: LIMITS_OK, MINT: KEY_1,
                        KEYS: (200, {"api_keys": [{"name": "mailivery-warmup", "api_key_id": "key_1"}]}),
                        ("DELETE", f"am:/inboxes/{INBOX}/api-keys/key_1"): (200, {})})
    wired = m.httpx.request

    def slow(method, url, **kw):
        if url.endswith("/campaigns/smtp"):
            raise httpx.ReadTimeout("slow")
        return wired(method, url, **kw)

    monkeypatch.setattr(m.httpx, "request", slow)
    resp = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": INBOX}), None)
    assert resp.status_code == 408 and a.classify("email.warmup", resp).kind == "provider_timeout"
    assert store.get("warmup", INBOX) is None






def test_resume_reconnects_with_a_fresh_key_when_the_credentials_failed(monkeypatch):
    a, store = _adapter()
    _warming(store, status="paused")
    calls = _wire(monkeypatch, {
        ("PATCH", "mv:/campaigns/126/resume-warmup"): [(400, {"code": "VALIDATION_CREDENTIALS_ERROR"}),
                                                       (200, {"code": "CAMPAIGN_WARMUP_RESUMED"})],
        MINT: (200, {"api_key": "am_secret_two", "api_key_id": "key_2"}),
        ("PATCH", "mv:/campaigns/126"): (200, {"data": {"id": 126}}),
        KEYS: (200, {"api_keys": [{"name": "mailivery-warmup", "api_key_id": "key_1"},
                                  {"name": "mailivery-warmup", "api_key_id": "key_2"}]}),
        ("DELETE", f"am:/inboxes/{INBOX}/api-keys/key_1"): (200, {}),
    })
    r = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": INBOX, "action": "resume"}), None)
    assert r.status_code == 200 and store.get("warmup", INBOX)["meta"]["key_id"] == "key_2"
    assert next(c for c in calls if c[:2] == ("PATCH", "mv:/campaigns/126"))[2]["data"]["imap_password"] == "am_secret_two"
    assert [c[1] for c in calls if c[0] == "DELETE"] == [f"am:/inboxes/{INBOX}/api-keys/key_1"]


def test_stop_deletes_the_campaign_revokes_the_key_and_ends_the_warmup(monkeypatch):
    a, store = _adapter()
    _warming(store)
    calls = _wire(monkeypatch, {
        ("DELETE", "mv:/campaigns/126"): (404, {"code": "CAMPAIGN_NOT_FOUND"}),
        KEYS: (200, {"api_keys": [{"name": "mailivery-warmup", "api_key_id": "key_1"}]}),
        ("DELETE", f"am:/inboxes/{INBOX}/api-keys/key_1"): (200, {}),
    })
    r = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": INBOX, "action": "stop"}), None)
    o = a.classify("email.warmup", r)
    assert o.kind == "succeeded" and not o.billable and store.get("warmup", INBOX) is None
    assert a.normalize("email.warmup", r)["status"] == "stopped"
    assert ("DELETE", f"am:/inboxes/{INBOX}/api-keys/key_1") in [(c[0], c[1]) for c in calls]


def test_a_campaign_deleted_at_mailivery_is_forgotten(monkeypatch):
    a, store = _adapter()
    _warming(store)
    _wire(monkeypatch, {("PATCH", "mv:/campaigns/126/pause-warmup"): (404, {"code": "CAMPAIGN_NOT_FOUND"}),
                        KEYS: (200, {"api_keys": []})})
    r = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": INBOX, "action": "pause"}), None)
    o = a.classify("email.warmup", r)
    assert o.kind == "no_match" and not o.billable and "start it again" in o.detail
    assert store.get("warmup", INBOX) is None


METRICS = {
    "2026-09-24": {"Warm Up": {"Total": 8, "landed In": {"inbox": 5, "not_found_or_deleted": 2, "trash": 1}},
                   "Replies": {"Total": 2, "landed In": {"inbox": 2}}},
    "2026-09-25": {"Warm Up": {"Total": 10, "landed In": {"spam": 1, "inbox": 8, "*FAILED_TO_READ*": 1}},
                   "Replies": {"total": None, "landed in": None}},
    "2026-09-26": {"Warm Up": {"Total": 9, "landed In": {"inbox": 7, "#8mi mailivery": 1, "spam": 1}},
                   "Replies": {"Total": 3, "landed In": {"inbox": 3}}},
}


def test_metrics_summary_rates_leave_unreadable_copies_out():
    s = _mod().metrics_summary(METRICS)
    assert (s["days"], s["sent"], s["replies"]) == (3, 27, 5)
    assert (s["landed_inbox"], s["landed_spam"]) == (25, 2)
    assert s["inbox_rate"] == round(25 / 29, 3) and s["spam_rate"] == round(2 / 29, 3)
    assert s["daily"][1] == {"date": "2026-09-25", "sent": 10, "replies": 0, "inbox": 8, "spam": 1}
    assert _mod().metrics_summary({})["inbox_rate"] is None
    assert _mod().metrics_summary({f"2026-09-{d:02d}": {} for d in range(1, 31)})["days"] == 14


def test_status_lists_every_warmup_in_one_call_and_details_one_inbox(monkeypatch):
    a, store = _adapter()
    _warming(store)
    store.put("warmup", "solo@getacme.com", "130", {"inbox_id": "solo@getacme.com", "status": "paused_unpaid", "emails_per_day": 10})
    calls = _wire(monkeypatch, {
        ("GET", "mv:/campaigns"): (200, {"data": [{"id": 126, "email": INBOX, "status_code": "active", "email_per_day": 20,
                                                   "filter_id": "#FH2"},
                                                  {"id": 130, "email": "solo@getacme.com", "status_code": "paused", "email_per_day": 10,
                                                   "spam_rate_in_last_14_days": -1}]}),
        ("GET", "mv:/campaigns/126"): (200, {"data": {"id": 126, "email": INBOX, "status_code": "connection-problem",
                                                     "email_per_day": 20, "emails_sent_today": 4, "scheduled_for_today": 9,
                                                     "ramp_up": "active", "filter_id": "#FH2", "spam_rate_in_last_14_days": 0,
                                                     "ramp_up_details": {"speed": "slow", "ramp_up_days": 60,
                                                                         "ramp_up_current_day_counter": 12}}}),
        ("PATCH", "mv:/campaigns/126/get-health-score"): (200, {"data": {"grade": "A", "spf": "valid", "dmarc": "valid",
                                                                         "mx": "valid", "domain_age": 30, "warmup_duration_days": 12}}),
        ("PATCH", "mv:/campaigns/126/get-metrics"): (200, {"data": METRICS}),
    })
    listing = a.execute("email.warmup_status", a.validate_input("email.warmup_status", {}), None)
    assert calls[0][2]["params"]["tags"] == "rg-abc123xy" and len(calls) == 1
    out = a.normalize("email.warmup_status", listing)
    assert out["count"] == 2 and "inbox_id" in out["next_step"]
    solo = next(w for w in out["warmups"] if w["inbox_id"] == "solo@getacme.com")
    assert solo["status"] == "paused_unpaid" and "top up" in solo["next_step"] and "health" not in solo
    assert solo["spam_rate_14d"] is None
    assert a.classify("email.warmup_status", listing).billable is False

    one = a.execute("email.warmup_status", a.validate_input("email.warmup_status", {"inbox_id": INBOX}), None)
    w = a.normalize("email.warmup_status", one)["warmups"][0]
    assert w["health"]["grade"] == "A" and w["health"]["warmup_days"] == 12
    assert w["ramp_up"] == {"status": "active", "speed": "slow", "day": 12, "days": 60}
    assert w["sent_today"] == 4 and w["last_14_days"]["landed_spam"] == 2
    assert w["provider_status"] == "connection-problem" and "action resume" in w["next_step"]

    fresh, _ = _adapter()
    empty = fresh.execute("email.warmup_status", fresh.validate_input("email.warmup_status", {"inbox_id": INBOX}), None)
    assert fresh.normalize("email.warmup_status", empty)["next_step"] == f"{INBOX} is not warming up: start it with email.warmup."
    with pytest.raises(_Err()):
        fresh.validate_input("email.warmup_status", {"inbox_id": "someone@else.com"})


def test_errors_are_explained_and_never_billed():
    a, _ = _adapter()
    R = lambda code, body: RawProviderResponse(code, body, 5)
    assert a.classify("email.warmup", R(401, {"code": "UNAUTHORIZED"})).detail == "mailivery rejected the platform credentials"
    assert "pool is full" in a.classify("email.warmup", R(403, {"code": "EMAIL_PER_DAY_LIMIT_EXCEED"})).detail
    minted = a.classify("email.warmup", R(403, {"code": "AGENTMAIL_KEY", "message": "AgentMail did not issue an inbox key: missing_permission"}))
    assert minted.kind == "provider_error" and "inbox key" in minted.detail
    assert a.classify("email.warmup", R(429, {})).kind == "provider_rate_limited"
    assert a.classify("email.warmup", R(503, {"error": "mailivery unreachable: ConnectError"})).kind == "provider_error"
    for code in (401, 403, 409, 429, 500):
        assert not a.classify("email.warmup", R(code, {})).billable






def test_sandbox_serves_the_warmup_capabilities_simulated(signed_up):
    r = signed_up["client"].post("/v1/run", json={"capability": "email.warmup_status", "input": {}},
                                 headers=signed_up["headers"]).json()
    assert r["status"] == "succeeded" and r["result"]["simulated"] is True and r["result"]["count"] == 1


EXTERNAL = "sam@corp-mail.com"
EMBED = ("GET", "mv:/embed/form/secure")
TAGGED = ("GET", "mv:/campaigns")


def _connect(a, monkeypatch):
    calls = _wire(monkeypatch, {EMBED: (200, {"code": "EMBED_FORM_URL_FETCHED", "data": {
        "url": "https://app.mailivery.io/embed/form?expires=1&identifier=x&signature=y"}})})
    p = a.validate_input("email.warmup", {"inbox_id": EXTERNAL.upper(), "action": "connect"})
    resp = a.execute("email.warmup", p, None)
    tags = calls[0][2]["params"]["tags"].split(",")
    return p, resp, tags


def _campaigns_by_tag(found: dict):
    return lambda kw: (200, {"data": found.get(kw["params"]["tags"], [])})






def test_connect_hands_out_a_tagged_hosted_form_link_free_and_touches_no_credential(monkeypatch):
    a, store = _adapter()
    Err = _Err()
    with pytest.raises(Err) as e:
        a.validate_input("email.warmup", {"inbox_id": INBOX, "action": "connect"})
    assert "needs no connection" in e.value.message
    with pytest.raises(Err):
        a.validate_input("email.warmup", {"inbox_id": "not-an-address", "action": "connect"})
    with pytest.raises(Err) as e:
        a.validate_input("email.warmup", {"inbox_id": EXTERNAL})
    assert e.value.code == "forbidden" and "action connect" in e.value.message
    p, resp, tags = _connect(a, monkeypatch)
    assert p["inbox_id"] == EXTERNAL and a.quote("email.warmup", p).price_micro == 0
    assert tags[0] == "rg-abc123xy" and tags[1].startswith("rgc-") and len(tags[1]) == 16
    row = store.get("connect", EXTERNAL)
    assert row["meta"]["tags"] == [tags[1]] and row["external_id"] == ""
    o = a.classify("email.warmup", resp)
    assert o.kind == "succeeded" and not o.billable and a.cost("email.warmup", p, resp) == (0, "estimated")
    out = a.normalize("email.warmup", resp)
    assert out["connect_url"].startswith("https://app.mailivery.io/embed/form") and out["status"] == "connecting"
    assert "never sees a password" in out["next_step"] and "—" not in out["next_step"]
    _wire(monkeypatch, {EMBED: (200, {"data": {"url": "http://app.mailivery.io/embed/form"}})})
    bad = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": EXTERNAL, "action": "connect"}), None)
    assert bad.status_code == 502 and a.classify("email.warmup", bad).kind == "provider_error"




def test_a_new_pending_microsoft_mailbox_is_started_not_resumed(monkeypatch):
    a, store = _adapter()
    store.put("connect", EXTERNAL, "777", {"inbox_id": EXTERNAL, "tags": ["rgc-aaaaaaaaaaaa"], "campaign_id": "777",
                                           "email": EXTERNAL})
    calls = _wire(monkeypatch, {
        ("GET", "mv:/campaigns/777"): (200, {"data": {"id": 777, "email": EXTERNAL, "status_code": "pending"}}),
        POOL: LIMITS_OK,
        ("PATCH", "mv:/campaigns/777/update-email-per-day"): (200, {}),
        ("PATCH", "mv:/campaigns/777/update-response-rate"): (200, {}),
        ("PATCH", "mv:/campaigns/777/enable-ramp-up"): (200, {}),
        ("PATCH", "mv:/campaigns/777/update-sending-schedule"): (200, {}),
        ("PATCH", "mv:/campaigns/777/start-warmup"): (200, {"code": "CAMPAIGN_WARMUP_STARTED"}),
    })
    resp = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": EXTERNAL}), None)
    assert resp.status_code == 200 and calls[-1][1] == "mv:/campaigns/777/start-warmup"


def test_a_connect_tag_adopts_only_one_new_mailbox_no_other_workspace_holds(monkeypatch):
    a, store = _adapter()
    now = datetime.now(timezone.utc)
    fresh = {"id": 9, "email": EXTERNAL, "status_code": "paused", "created_at": now.isoformat()}

    def connect(tag, **meta):
        store.put("connect", EXTERNAL, "", {"inbox_id": EXTERNAL, "tags": [tag], "requested_at": now.isoformat(), **meta})

    connect("rgc-one")
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-one": [fresh, {**fresh, "id": 10, "email": "x@y.com"}]})})
    assert a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL))["inbox_id"] == EXTERNAL
    assert store.get("connect", EXTERNAL)["external_id"] == ""
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-one": [{**fresh, "created_at": (now - timedelta(days=3)).isoformat()}]})})
    assert a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL)) == {} and store.get("connect", EXTERNAL) is None
    connect("rgc-two")
    store.elsewhere.add(("mailivery", "warmup", "9"))
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-two": [fresh]})})
    assert a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL)) == {} and store.get("connect", EXTERNAL) is None
    store.elsewhere.clear()
    connect("rgc-three")
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-three": [{**fresh, "tags": ["rg-other"]}]})})
    assert a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL)).get("campaign_id") is None
    connect("rgc-four", requested_at=(now - timedelta(days=2)).isoformat())
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({})})
    assert a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL)) == {} and store.get("connect", EXTERNAL) is None
    connect("rgc-five")
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-five": [{**fresh, "email": "Sam.Lee@Corp-Mail.com"}]})})
    meta = a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL))
    assert meta["email"] == "sam.lee@corp-mail.com" and store.get("connect", EXTERNAL) is None
    assert store.get("connect", "sam.lee@corp-mail.com")["external_id"] == "9"


def test_stop_before_start_disconnects_and_a_cancelled_link_deletes_what_it_makes(monkeypatch):
    a, store = _adapter()
    now = datetime.now(timezone.utc)
    store.put("connect", EXTERNAL, "31", {"inbox_id": EXTERNAL, "tags": ["rgc-x"], "campaign_id": "31", "email": EXTERNAL})
    calls = _wire(monkeypatch, {("DELETE", "mv:/campaigns/31"): (200, {"code": "CAMPAIGN_DELETED"})})
    p = a.validate_input("email.warmup", {"inbox_id": EXTERNAL, "action": "stop"})
    assert p["_plan"]["op"] == "disconnect"
    r = a.execute("email.warmup", p, None)
    assert a.classify("email.warmup", r).kind == "succeeded" and store.get("connect", EXTERNAL) is None
    assert a.normalize("email.warmup", r)["status"] == "disconnected" and len(calls) == 1
    store.put("connect", EXTERNAL, "", {"inbox_id": EXTERNAL, "tags": ["rgc-y"], "requested_at": now.isoformat(),
                                        "link_expires_at": (now + timedelta(minutes=10)).isoformat()})
    _wire(monkeypatch, {TAGGED: _campaigns_by_tag({})})
    a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": EXTERNAL, "action": "stop"}), None)
    assert store.get("connect", EXTERNAL)["meta"]["cancelled"] is True
    calls = _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-y": [{"id": 32, "email": EXTERNAL, "status_code": "active",
                                                                     "created_at": now.isoformat()}]}),
                                ("DELETE", "mv:/campaigns/32"): (200, {})})
    assert a.settle_connect(EXTERNAL, store.get("connect", EXTERNAL)) == {}
    assert ("DELETE", "mv:/campaigns/32") in [(c[0], c[1]) for c in calls] and store.get("connect", EXTERNAL) is None


def test_an_external_warmup_never_mints_or_revokes_agentmail_keys(monkeypatch):
    a, store = _adapter()
    store.put("warmup", EXTERNAL, "501", {"inbox_id": EXTERNAL, "source": "external", "emails_per_day": 20,
                                          "paid_per_day": 20, "status": "paused",
                                          "charged_through": (datetime.now(timezone.utc) + timedelta(days=9)).isoformat()})
    calls = _wire(monkeypatch, {("PATCH", "mv:/campaigns/501/resume-warmup"): (400, {"code": "VALIDATION_CREDENTIALS_ERROR"})})
    r = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": EXTERNAL, "action": "resume"}), None)
    o = a.classify("email.warmup", r)
    assert o.kind == "provider_error" and not o.billable and "action connect" in o.detail
    assert [c[1] for c in calls] == ["mv:/campaigns/501/resume-warmup"]
    calls = _wire(monkeypatch, {("DELETE", "mv:/campaigns/501"): (200, {})})
    r = a.execute("email.warmup", a.validate_input("email.warmup", {"inbox_id": EXTERNAL, "action": "stop"}), None)
    assert [c[1] for c in calls] == ["mv:/campaigns/501"] and store.get("warmup", EXTERNAL) is None
    assert "dropped its sign-in" in a.normalize("email.warmup", r)["next_step"]
    m = _mod()
    plan = a.validate_input("email.warmup", {"inbox_id": INBOX})
    assert plan["_plan"]["charge_micro"] == m.monthly_micro(20)


SEEDS = ["seed1@test-gmail.com", "seed2@test-outlook.com", "test-101@seed.mailivery.io"]






def test_unschedule_disables_the_schedule_free_and_only_for_a_repeating_test(monkeypatch):
    a, store = _adapter()
    with pytest.raises(_Err()) as e:
        a.validate_input("email.placement_test", {"action": "unschedule", "test_id": "123"})
    assert "does not repeat" in e.value.message
    config = {"hour": 9, "minute": 0, "timezone": "UTC", "day_of_week": 1}
    store.put("placement_schedule", "123", "123", {"test_id": "123", "every": "weekly", "config": config, "status": "active"})
    calls = _wire(monkeypatch, {("POST", "mv:/inbox-placement-tests/123/schedule"): (200, {})})
    p = a.validate_input("email.placement_test", {"action": "unschedule", "test_id": "123"})
    assert a.quote("email.placement_test", p).price_micro == 0
    r = a.execute("email.placement_test", p, None)
    assert calls[0][2]["json"] == {"schedule_type": "weekly", "schedule_config": config, "enabled": False}
    assert store.get("placement_schedule", "123")["meta"]["status"] == "stopped"
    o = a.classify("email.placement_test", r)
    assert o.kind == "succeeded" and not o.billable
    assert a.normalize("email.placement_test", r)["status"] == "stopped"


RESULTS = {"test_id": 123, "status": "completed", "completed_at": "2026-10-20T10:45:00Z",
           "summary": {"total_emails": 20, "detected_emails": 20},
           "placement": {"inbox_count": 15, "inbox_rate": 75, "spam_count": 4, "spam_rate": 20, "promotions_count": 1,
                         "promotions_rate": 5, "blocked_count": 0, "blocked_rate": 0, "not_delivered_count": 0,
                         "not_delivered_rate": 0},
           "provider_breakdown": {"gmail_consumer": {"total": 5, "inbox": 4, "spam": 1, "promotions": 0, "inbox_rate": 80},
                                  "google_workspace": {"total_emails": 5, "inbox_count": 2, "spam_count": 3, "inbox_rate": 40}},
           "technical_insights": {"authentication": {"spf": "pass", "dkim": "fail", "dmarc": "pass"},
                                  "domain_reputation": "good", "ip_reputation": "fair"},
           "recommendations": ["DKIM fails on mail.getacme.com"],
           "emails": [{"email": "seed1@test-gmail.com", "provider": "gmail", "provider_type": "consumer", "status": "detected",
                       "placement_category": "inbox", "placement_folder": "INBOX",
                       "detection_timestamp": "2026-10-20T10:35:12Z"}]}


def test_results_read_one_tests_placement_by_provider_and_seed(monkeypatch):
    a, store = _adapter()
    with pytest.raises(_Err()) as e:
        a.validate_input("email.placement_results", {"test_id": "999"})
    assert e.value.code == "forbidden"
    store.put("placement_test", "123", "123", {"test_id": "123", "name": "Q4 opener", "method": "inbox",
                                               "inbox_id": INBOX, "created_at": "2026-10-20T10:30:00+00:00"})
    _wire(monkeypatch, {
        ("GET", "mv:/inbox-placement-tests/123"): (200, {"data": {"id": 123, "status": "completed", "content_analysis": {
            "overall_score": 9, "max_score": 10, "grade": "A", "cold_email_grade": "B", "spam_risk_level": "Low Risk",
            "issues": [{"title": "Low Word Count"}]}}}),
        ("GET", "mv:/inbox-placement-tests/123/results"): (200, {"data": RESULTS}),
    })
    r = a.execute("email.placement_results", a.validate_input("email.placement_results", {"test_id": "123"}), None)
    assert a.classify("email.placement_results", r).billable is False
    t = a.normalize("email.placement_results", r)["tests"][0]
    assert t["placement"]["inbox_rate"] == 0.75 and t["placement"]["spam"] == 4
    providers = {p["provider"]: p for p in t["providers"]}
    assert providers["gmail_consumer"]["inbox"] == 4 and providers["google_workspace"]["inbox_rate"] == 0.4
    assert providers["google_workspace"]["spam"] == 3
    assert t["authentication"]["dkim"] == "fail" and t["recommendations"] == ["DKIM fails on mail.getacme.com"]
    assert t["emails"][0] == {"seed": "seed1@test-gmail.com", "provider": "gmail", "type": "consumer", "placement": "inbox",
                              "folder": "INBOX", "detected_at": "2026-10-20T10:35:12Z"}
    assert t["content"]["grade"] == "A" and t["content"]["issues"] == ["Low Word Count"]
    assert "Under 80%" in t["next_step"]
    calls = _wire(monkeypatch, {("GET", "mv:/inbox-placement-tests/123"): (200, {"data": {"id": 123, "status": "detecting"}})})
    running = a.normalize("email.placement_results", a.execute("email.placement_results", {"test_id": "123"}, None))
    assert len(calls) == 1 and "Running" in running["next_step"]


def test_results_list_only_this_workspaces_tests_by_their_tag(monkeypatch):
    a, store = _adapter()
    empty = a.normalize("email.placement_results", a.execute("email.placement_results", {}, None))
    assert empty["count"] == 0 and "email.placement_test" in empty["next_step"]
    store.put("placement_test", "124", "124", {"test_id": "124", "method": "seed_list", "seed_list": SEEDS,
                                               "tracking_code": "plcmntchckr-abc", "created_at": "2026-10-20T11:00:00+00:00"})
    store.put("placement_test", "123", "123", {"test_id": "123", "method": "inbox", "created_at": "2026-10-20T10:00:00+00:00"})
    store.put("placement_schedule", "123", "123", {"every": "weekly", "status": "active", "config": {"hour": 9}})
    calls = _wire(monkeypatch, {("GET", "mv:/inbox-placement-tests"): (200, {"data": [
        {"id": 123, "status": "completed", "test_result": {"inbox_rate": 95, "spam_rate": 5}},
        {"id": 124, "status": "pending_send"},
        {"id": 999, "status": "completed"}]})})
    out = a.normalize("email.placement_results", a.execute("email.placement_results", {}, None))
    assert calls[0][2]["params"]["search"] == "rg-abc123xy"
    assert [t["test_id"] for t in out["tests"]] == ["124", "123"]
    pending, done = out["tests"]
    assert pending["seed_list"] == SEEDS and "plcmntchckr-abc" in pending["next_step"]
    assert done["placement"]["inbox_rate"] == 0.95 and done["schedule"]["every"] == "weekly" and "seed_list" not in done
    assert "test_id 123" in done["next_step"]


def test_monitor_targets_are_normalized_domains_or_public_ips():
    m = _mod()
    assert m._monitor_target("https://www.GetAcme.com/pricing") == ("domain", "getacme.com")
    assert m._monitor_target("alex@getacme.com") == ("domain", "getacme.com")
    assert m._monitor_target("8.8.8.8") == ("ip", "8.8.8.8")
    assert m._monitor_target("2001:4860:4860::8888") == ("ip", "2001:4860:4860::8888")
    for bad in ("", "localhost", "10.0.0.1", "127.0.0.1", "not a domain", "getacme", "a/b"):
        with pytest.raises(_Err()):
            m._monitor_target(bad)




def test_blacklist_status_lists_this_workspaces_monitors_and_one_monitors_checks(monkeypatch):
    a, store = _adapter()
    assert a.normalize("email.blacklist_status", a.execute("email.blacklist_status", {}, None))["count"] == 0
    store.put("blacklist", "getacme.com", "42", {"domain": "getacme.com", "type": "domain", "status": "active",
                                                 "charged_through": "2026-11-19T00:00:00+00:00"})
    store.put("blacklist", "203.0.113.9", "43", {"domain": "203.0.113.9", "type": "ip", "status": "active"})
    listing = {"data": [{"id": 42, "domain_ip": "getacme.com", "detections": 2, "impact": "High", "last_updated": "5 minutes ago"},
                        {"id": 43, "domain_ip": "203.0.113.9", "detections": 0, "impact": "None"},
                        {"id": 77, "domain_ip": "someone-else.com", "detections": 9}]}
    _wire(monkeypatch, {("GET", "mv:/blacklists"): (200, listing)})
    out = a.normalize("email.blacklist_status", a.execute("email.blacklist_status", {}, None))
    by = {m["domain"]: m for m in out["monitors"]}
    assert set(by) == {"getacme.com", "203.0.113.9"}
    assert by["getacme.com"]["detections"] == 2 and by["getacme.com"]["impact"] == "high"
    assert "last_updated" not in by["getacme.com"] and "Listed now: getacme.com" in out["next_step"]
    with pytest.raises(_Err()):
        a.validate_input("email.blacklist_status", {"domain": "notmine.com"})
    _wire(monkeypatch, {("GET", "mv:/blacklists"): (200, listing),
                        ("GET", "mv:/blacklists/42"): (200, {"data": {"data": [
                            {"name": "getacme.com", "detections": 2, "created_at": "2026-10-20T06:00:00Z", "blacklists": [
                                {"id": "spamhaus_zen", "name": "Spamhaus ZEN", "detected": True},
                                {"id": "barracuda_brbl", "name": "Barracuda BRBL", "detected": True},
                                {"id": "spamcop", "name": "SpamCop", "detected": False}]},
                            {"name": "getacme.com", "detections": 0, "created_at": "2026-10-19T06:00:00Z", "blacklists": []}],
                            "meta": {"current_page": 1}}})})
    one = a.normalize("email.blacklist_status", a.execute("email.blacklist_status",
                                                          a.validate_input("email.blacklist_status", {"domain": "getacme.com"}), None))
    assert one["checks"][0] == {"checked_at": "2026-10-20T06:00:00Z", "detections": 2, "lists_checked": 3,
                                "listed_on": ["Spamhaus ZEN", "Barracuda BRBL"]}
    assert one["monitors"][0]["listed_on"] == ["Spamhaus ZEN", "Barracuda BRBL"] and "Spamhaus ZEN" in one["next_step"]
    assert list(one)[0] == "checks"


def test_a_watch_on_blacklist_status_flags_a_new_listing_not_a_renewal():
    from app import watch

    def record(**over):
        return {"domain": "getacme.com", "type": "domain", "status": "active", "detections": 0, "impact": "none",
                "charged_through": "2026-11-19T00:00:00+00:00", "next_step": "Not listed on the last check.", **over}

    assert watch.record_key(record()) == ("domain", "getacme.com")
    assert watch.fingerprint(record()) == watch.fingerprint(record(charged_through="2026-12-19T00:00:00+00:00"))
    assert watch.fingerprint(record()) != watch.fingerprint(record(detections=1, impact="high"))






def test_hold_connected_finds_and_holds_mailboxes_nobody_started(signed_up, monkeypatch):
    from app.db import SessionLocal
    from app.executor import ResourceStore
    from app.ops import warmups as ops

    m = _mod()
    db = SessionLocal()
    try:
        store = ResourceStore(db, signed_up["org"], "mailivery")
        now = datetime.now(timezone.utc)
        store.put("connect", EXTERNAL, "", {"inbox_id": EXTERNAL, "tags": ["rgc-held"], "requested_at": now.isoformat()})
        store.put("connect", "old@corp-mail.com", "", {"tags": ["rgc-old"], "requested_at": (now - timedelta(days=2)).isoformat()})
        store.put("connect", "wait@corp-mail.com", "", {"tags": ["rgc-wait"], "requested_at": now.isoformat()})
        calls = _wire(monkeypatch, {TAGGED: _campaigns_by_tag({"rgc-held": [{"id": 88, "email": EXTERNAL, "status_code": "active",
                                                                             "created_at": now.isoformat()}]}),
                                    ("PATCH", "mv:/campaigns/88/pause-warmup"): (200, {})})
        results = {r["inbox"]: r["result"] for r in ops.hold_connected(db)}
        assert results == {EXTERNAL: "connected, held", "old@corp-mail.com": "forgotten", "wait@corp-mail.com": "waiting"}
        assert store.get("connect", EXTERNAL)["external_id"] == "88" and store.get("connect", "old@corp-mail.com") is None
        assert ("PATCH", "mv:/campaigns/88/pause-warmup") in [(c[0], c[1]) for c in calls]
        assert m.API_BASE
        calls.clear()
        assert {r["inbox"] for r in ops.hold_connected(db)} == {"wait@corp-mail.com"}
    finally:
        db.close()




def test_sandbox_serves_placement_tests_and_blacklists_simulated(signed_up):
    from app import billing
    from app.db import SessionLocal

    with SessionLocal() as db:
        billing.credit(db, billing.get_or_create_wallet(db, signed_up["org"]).id, 20_000_000, "topup", note="test")

    def run(capability, payload):
        return signed_up["client"].post("/v1/run", json={"capability": capability, "input": payload},
                                        headers=signed_up["headers"]).json()

    t = run("email.placement_test", {})
    assert t["status"] == "succeeded" and t["result"]["simulated"] is True and t["result"]["seed_list"]
    assert run("email.placement_results", {"test_id": "1"})["result"]["tests"][0]["placement"]["inbox_rate"] == 0.85
    assert run("email.blacklist_monitor", {"domain": "getacme.com"})["result"]["domain"] == "getacme.com"
    assert run("email.blacklist_status", {})["result"]["count"] == 1
    c = run("email.warmup", {"inbox_id": "sam@corp-mail.com", "action": "connect"})
    assert c["status"] == "succeeded" and c["result"]["connect_url"].startswith("https://")


def test_the_plan_read_shows_pool_test_credits_and_monitors_without_writing(monkeypatch):
    from app.ops import warmups as ops

    calls = _wire(monkeypatch, {POOL: LIMITS_OK,
                                ("GET", "mv:/inbox-placement-tests/wallet"): (200, {"data": {"available_credits": 10}}),
                                ("GET", "mv:/blacklists"): (401, {"code": "UNAUTHORIZED", "message": "Unauthenticated."})})
    out = ops.plan()
    assert out["pool"]["email_per_day"]["available"] == 200 and out["placement_test_wallet"]["available_credits"] == 10
    assert out["blacklist_monitors"] == {"error": 401, "message": "Unauthenticated."}
    assert {c[0] for c in calls} == {"GET"}


def test_status_names_each_mailboxes_client_sums_per_client_and_filters(monkeypatch):
    a, store = _adapter()
    _warming(store)
    store.put("warmup", "solo@getacme.com", "130", {"inbox_id": "solo@getacme.com", "status": "active", "emails_per_day": 10})
    mail = store.for_provider("agentmail")
    mail.put("domain", "getacme.com", "getacme.com", {"client": "acme"})
    mail.put("inbox", "solo@getacme.com", "solo@getacme.com", {"domain": "getacme.com", "client": "globex"})
    campaigns = {("GET", "mv:/campaigns"): (200, {"data": [
        {"id": 126, "email": INBOX, "status_code": "active", "email_per_day": 20, "spam_rate_in_last_14_days": 2},
        {"id": 130, "email": "solo@getacme.com", "status_code": "active", "email_per_day": 10}]})}
    _wire(monkeypatch, campaigns)
    out = a.normalize("email.warmup_status", a.execute("email.warmup_status", a.validate_input("email.warmup_status", {}), None))
    assert {w["inbox_id"]: w["client"] for w in out["warmups"]} == {INBOX: "acme", "solo@getacme.com": "globex"}
    assert [(c["client"], c["inboxes"], c["emails_per_day"]) for c in out["by_client"]] == [("acme", 1, 20), ("globex", 1, 10)]
    _wire(monkeypatch, campaigns)
    one = a.normalize("email.warmup_status", a.execute("email.warmup_status", a.validate_input("email.warmup_status", {"client": "Globex"}), None))
    assert [w["inbox_id"] for w in one["warmups"]] == ["solo@getacme.com"] and one["count"] == 1
