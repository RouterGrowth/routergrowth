
import importlib
import json
import time

import httpx
import pytest

from app.catalog import PROVIDERS, effective_status, is_listed, provider_status

IK = importlib.import_module("app.adapters.inboxkit")
KEYED = IK.keyed
KV = importlib.import_module("app.keyvault")
Err = importlib.import_module("app.errors").ApiError

ORG = "org_ABC123xyz"
MASTER = "m" * 48
KEY = "ik_live_0123456789abcdefWXYZ"
BASE = "https://api.inboxkit.com"
WS1 = {"uid": "11111111-1111-4111-8111-111111111111", "name": "Main"}
WS2 = {"uid": "22222222-2222-4222-8222-222222222222", "name": "Client B"}


class _Store:

    def __init__(self):
        self.rows, self.sealed = {}, {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None
    def keep_key(self, ext, api_key):
        self.sealed[ext] = KV.seal(api_key, f"{ORG}|inboxkit|{ext}")
        return KV.hint(api_key)
    def key(self, ext):
        return KEYED.Secret(KV.unseal(self.sealed[ext], f"{ORG}|inboxkit|{ext}")) if ext in self.sealed else None
    def drop_key(self, ext): return self.sealed.pop(ext, None) is not None


class _R:
    def __init__(self, code, body):
        self.status_code, self._b, self.content, self.text = code, body, b"x", json.dumps(body)
    def json(self): return self._b


@pytest.fixture
def vault(monkeypatch):
    s = KV.get_settings()
    assert s is KEYED.get_settings()
    monkeypatch.setattr(s, "provider_keys_secret", MASTER)
    monkeypatch.setattr(s, "provider_keys_secret_old", "")
    monkeypatch.setattr(s, "inboxkit_base_url", BASE)
    return s


@pytest.fixture
def api(monkeypatch, vault):
    seen, answers = [], {}

    def fake(method, url, **kw):
        assert url.startswith(BASE + "/")
        request = httpx.Request(method, url)
        next(kw["auth"].auth_flow(request))
        seen.append({"method": method, "path": url[len(BASE):], "json": kw.get("json"), "params": kw.get("params"),
                     "headers": kw.get("headers") or {}, "authorization": request.headers.get("Authorization")})
        answer = answers.get((method, url[len(BASE):]), (404, {"error": True, "message": "not found"}))
        return _R(*(answer(kw) if callable(answer) else answer))
    monkeypatch.setattr(KEYED, "send", fake)
    return type("A", (), {"seen": seen, "answers": answers})


def _adapter(connected=True, workspaces=(WS1,), store=None):
    a = IK.InboxKitAdapter(0)
    store = store or _Store()
    if connected:
        store.put(IK.KIND, "main", "kc_1", {"status": "OK", "team": "Acme Outbound", "key_hint": KEY[-4:],
                                            "connected_at": "2026-12-08T10:00:00Z", "workspaces": list(workspaces)})
        store.keep_key("kc_1", KEY)
    a.context = {"organization_id": ORG, "resources": store}
    return a


def _run(a, cap, payload):
    p = a.validate_input(cap, payload)
    resp = a.execute(cap, p, None)
    outcome = a.classify(cap, resp)
    return outcome, (a.normalize(cap, resp) if outcome.kind in ("succeeded", "no_match") else None), resp


def test_a_key_is_sealed_bound_to_its_row_and_opens_only_there(vault):
    sealed = KV.seal(KEY, "org_a|inboxkit|kc_1")
    assert KEY not in sealed and sealed.startswith("v1:")
    assert KV.unseal(sealed, "org_a|inboxkit|kc_1") == KEY
    assert KV.seal(KEY, "org_a|inboxkit|kc_1") != sealed
    for aad in ("org_b|inboxkit|kc_1", "org_a|other|kc_1", "org_a|inboxkit|kc_2"):
        with pytest.raises(KV.VaultError):
            KV.unseal(sealed, aad)
    version, kid, blob = sealed.split(":")
    with pytest.raises(KV.VaultError):
        KV.unseal(f"{version}:{kid}:{blob[:-4]}AAAA", "org_a|inboxkit|kc_1")
    with pytest.raises(KV.VaultError):
        KV.unseal("nonsense", "org_a|inboxkit|kc_1")
    assert KV.hint(KEY) == "WXYZ" and KV.hint("short") == ""


def test_without_a_master_secret_nothing_is_stored_or_opened(vault, monkeypatch):
    sealed = KV.seal(KEY, "a")
    for value in ("", "too-short"):
        monkeypatch.setattr(vault, "provider_keys_secret", value)
        assert not KV.configured()
        with pytest.raises(KV.VaultError):
            KV.seal(KEY, "a")
        with pytest.raises(KV.VaultError):
            KV.unseal(sealed, "a")


def test_a_rotated_master_secret_still_opens_old_seals_until_it_is_dropped(vault, monkeypatch):
    sealed = KV.seal(KEY, "a")
    monkeypatch.setattr(vault, "provider_keys_secret", "n" * 48)
    monkeypatch.setattr(vault, "provider_keys_secret_old", MASTER)
    assert KV._open(sealed, "a") == (KEY, True)
    fresh = KV.seal(KEY, "a")
    assert fresh.split(":")[1] != sealed.split(":")[1] and KV._open(fresh, "a") == (KEY, False)
    monkeypatch.setattr(vault, "provider_keys_secret_old", "")
    with pytest.raises(KV.VaultError):
        KV.unseal(sealed, "a")


def test_the_key_rides_in_an_auth_object_not_in_headers(vault):
    auth = IK.InboxKitAdapter.auth(KEYED.Secret(KEY))
    assert KEY not in repr(auth) and KEY not in repr(KEYED.Secret(KEY))
    request = httpx.Request("GET", BASE + "/v1/api/account")
    next(auth.auth_flow(request))
    assert request.headers["Authorization"] == f"Bearer {KEY}"


def test_a_paste_link_is_signed_for_one_connection_and_expires(vault):
    token = KEYED.link_token(ORG, "inboxkit", "main", "kc_1")
    assert KEYED.read_token(token) == {"organization_id": ORG, "provider": "inboxkit", "name": "main", "connection_id": "kc_1"}
    assert KEYED.read_token(token, at=time.time() + KEYED.LINK_TTL_S + 5) is None
    raw, sig = token.rsplit(".", 1)
    other = KEYED.link_token("org_other", "inboxkit", "main", "kc_1").rsplit(".", 1)[0]
    assert KEYED.read_token(f"{other}.{sig}") is None
    assert KEYED.read_token(raw) is None and KEYED.read_token("x.y") is None and KEYED.read_token("") is None


def test_account_issues_a_link_and_never_takes_a_key(api):
    a = _adapter(connected=False)
    outcome, out, _ = _run(a, "inboxkit.account", {"name": "Main"})
    assert outcome.kind == "succeeded" and outcome.detail == "connect link issued"
    assert out["status"] == "PENDING" and not out["connected"] and out["account_id"].startswith("kc_")
    assert "/connect/key/" in out["connect_url"] and "Never ask for the key" in out["next_step"]
    info = KEYED.read_token(out["connect_url"].rsplit("/", 1)[1])
    assert info == {"organization_id": ORG, "provider": "inboxkit", "name": "main", "connection_id": out["account_id"]}
    again = _run(a, "inboxkit.account", {"name": "main"})[1]
    assert again["connect_url"] == out["connect_url"] and again["account_id"] == out["account_id"]
    _run(a, "inboxkit.account", {"name": "main", "api_key": KEY})
    assert not a.context["resources"].sealed and KEY not in json.dumps(list(a.context["resources"].rows.values()))
    assert not api.seen


def test_an_unused_link_is_replaced_and_the_old_one_dies(api):
    a = _adapter(connected=False)
    first = _run(a, "inboxkit.account", {"name": "main"})[1]
    row = a.context["resources"].get(IK.KIND, "main")
    row["meta"]["link_made"] = time.time() - KEYED.LINK_TTL_S
    listing = _run(a, "inboxkit.accounts", {})[1]
    assert listing["accounts"][0]["connect_url"] == "" and "fresh one" in listing["next_step"]
    second = _run(a, "inboxkit.account", {"name": "main"})[1]
    assert second["account_id"] != first["account_id"] and second["connect_url"] != first["connect_url"]


def test_connecting_is_refused_while_the_vault_is_off(api, vault, monkeypatch):
    monkeypatch.setattr(vault, "provider_keys_secret", "")
    outcome, _, resp = _run(_adapter(connected=False), "inboxkit.account", {"name": "main"})
    assert resp.status_code == 503 and outcome.kind == "provider_error" and "not switched on" in outcome.detail


def test_accounts_lists_what_is_connected_without_the_key(api):
    a = _adapter()
    outcome, out, _ = _run(a, "inboxkit.accounts", {})
    assert outcome.kind == "succeeded" and out["count"] == 1
    assert out["accounts"][0] == {"name": "main", "account_id": "kc_1", "status": "OK", "connected": True,
                                  "team": "Acme Outbound", "key_hint": "WXYZ", "connected_at": "2026-12-08T10:00:00Z",
                                  "connect_url": ""}
    assert KEY not in json.dumps(out) and not api.seen


def test_a_data_call_without_a_connection_says_how_to_connect(api):
    with pytest.raises(Err) as e:
        _adapter(connected=False).validate_input("inboxkit.mailboxes", {})
    assert "inboxkit.account" in e.value.message
    a = _adapter()
    with pytest.raises(Err) as e:
        a.validate_input("inboxkit.mailboxes", {"account_id": "someone-else"})
    assert e.value.code == "forbidden"


MAILBOX = {"uid": "mb_1", "username": "jane", "domain_name": "acme-mail.com", "first_name": "Jane", "last_name": "Doe",
           "platform": "GOOGLE", "status": "active", "forwarding_email": "", "tags": ["q4"], "sequencer_status": "exported",
           "renewal_date": "2027-01-08", "createdAt": "2026-11-01T00:00:00Z", "profile_picture": "https://x/y.png"}


def test_mailboxes_reads_one_workspace_with_the_workspaces_key(api):
    api.answers[("POST", "/v1/api/mailboxes/list")] = (200, {"error": False, "mailboxes": [MAILBOX], "total": 41, "pages": 9})
    a = _adapter()
    outcome, out, _ = _run(a, "inboxkit.mailboxes", {"domain": "Acme-Mail.com", "status": "active", "platform": "google",
                                                      "query": "jane", "limit": 5, "page": 2})
    assert outcome.kind == "succeeded"
    call = api.seen[0]
    assert (call["method"], call["path"]) == ("POST", "/v1/api/mailboxes/list")
    assert call["authorization"] == f"Bearer {KEY}" and call["headers"]["X-Workspace-Id"] == WS1["uid"]
    assert "Authorization" not in call["headers"]
    assert call["json"] == {"page": 2, "limit": 5, "keyword": "jane", "domain": "acme-mail.com", "status": "active",
                            "platform": "GOOGLE"}
    assert out["mailboxes"][0]["email"] == "jane@acme-mail.com" and out["mailboxes"][0]["platform"] == "google"
    assert "profile_picture" not in out["mailboxes"][0]
    assert (out["count"], out["total"], out["page"], out["pages"], out["workspace"], out["account"]) == (1, 41, 2, 9, "Main", "main")
    assert KEY not in json.dumps(out)


def test_an_account_with_several_workspaces_must_name_one(api):
    api.answers[("GET", "/v1/api/workspaces/list")] = (200, {"error": False, "workspaces": [WS1, WS2]})
    api.answers[("POST", "/v1/api/domains/list")] = (200, {"error": False, "domains": [
        {"uid": "d1", "name": "acme-mail.com", "status": "active", "assigned_mailboxes": "3", "nameserver_match_status": "moved"}],
        "total": 1, "pages": 1, "status_counts": {"active": 1}, "nameserver_status_counts": {"moved": 1}})
    a = _adapter(workspaces=(WS1, WS2))
    outcome, _, resp = _run(a, "inboxkit.domains", {})
    assert outcome.kind == "provider_error" and "2 workspaces (Client B, Main)" in outcome.detail
    assert resp.payload["_layer"] == "guard" and not [c for c in api.seen if c["path"] == "/v1/api/domains/list"]
    outcome, out, _ = _run(a, "inboxkit.domains", {"workspace": "client b"})
    assert outcome.kind == "succeeded" and out["workspace"] == "Client B"
    assert api.seen[-1]["headers"]["X-Workspace-Id"] == WS2["uid"]
    assert out["domains"][0]["nameserver_status"] == "moved" and out["nameserver_status_counts"] == {"moved": 1}
    outcome, _, _ = _run(a, "inboxkit.domains", {"workspace": "Nope"})
    assert outcome.kind == "provider_error" and 'no workspace "Nope"' in outcome.detail


def test_a_workspace_made_after_connecting_is_found(api):
    api.answers[("GET", "/v1/api/workspaces/list")] = (200, {"error": False, "workspaces": [WS1, WS2]})
    api.answers[("GET", "/v1/api/warmup/stats")] = (200, {"error": False, "stats": {"totalCount": 2, "activeCount": 2, "avgHealthScore": 91.5}})
    api.answers[("POST", "/v1/api/warmup/list")] = (200, {"error": False, "total": 1, "pages": 1, "subscriptions": [
        {"mailbox_email": "jane@acme-mail.com", "status": "active", "health_status": "good",
         "cached_stats": {"health_score": 91.5, "inbox_rate": 0.97, "warmup_day": 12, "current_volume": 20, "target_volume": 40}}]})
    a = _adapter(workspaces=(WS1,))
    outcome, out, _ = _run(a, "inboxkit.warmup", {"workspace": "Client B", "status": "active"})
    assert outcome.kind == "succeeded" and out["workspace"] == "Client B"
    assert out["stats"]["average_health_score"] == 91.5 and out["mailboxes"][0]["warmup_day"] == 12
    assert a.context["resources"].get(IK.KIND, "main")["meta"]["workspaces"] == [WS1, WS2]


def test_dns_checks_named_domains_and_repairs_nothing(api):
    api.answers[("POST", "/v1/api/dns/verify")] = (200, {"error": False, "summary": {"total_requested": 1, "critical": 1}, "results": [
        {"domain": "acme-mail.com", "overall_health": "critical", "needs_repair": True, "platform": "GOOGLE", "message": "1 missing",
         "records": [{"label": "SPF", "type": "TXT", "host": "acme-mail.com", "status": "missing", "issue": "no SPF",
                      "current_value": None, "expected_value": "v=spf1 include:_spf.google.com ~all"},
                     {"label": "MX", "type": "MX", "host": "acme-mail.com", "status": "ok", "current_value": "x", "expected_value": "x"}]}]})
    outcome, out, _ = _run(_adapter(), "inboxkit.dns", {"domains": ["Acme-Mail.com", "acme-mail.com"]})
    assert outcome.kind == "succeeded" and api.seen[-1]["json"] == {"domains": ["acme-mail.com"]}
    spf, mx = out["domains"][0]["records"]
    assert spf["expected_value"].startswith("v=spf1") and "expected_value" not in mx
    assert out["summary"] == {"total_requested": 1, "critical": 1} and "nothing was repaired" in out["note"]
    for bad in ({}, {"domains": []}, {"domains": ["not a domain"]}, {"domains": ["a.com/../x"]}, {"domains": [f"d{i}.com" for i in range(51)]}):
        with pytest.raises(Err):
            _adapter().validate_input("inboxkit.dns", bad)


def test_health_names_mailboxes_by_address(api):
    base = "/v1/api/email-insights/workspace"
    api.answers[("GET", f"{base}/overview")] = (200, {"success": True, "data": {"sent": 900, "reply": 27, "bounce_hard": 9, "bounce_rate": 0.01, "reply_rate": 0.03}})
    api.answers[("GET", f"{base}/mailboxes-health")] = (200, {"success": True, "data": [
        {"mailbox_id": "mb_1", "status": "healthy", "sent_non_warmup_7d": 120, "reply_7d": 4, "bounce_7d": 1, "bounce_rate_percent": 0.8}]})
    api.answers[("GET", f"{base}/high-bounce-mailboxes")] = (200, {"success": True, "data": {"mailboxes": [
        {"mailbox_id": "mb_2", "bounce_rate": 0.12, "total_sent": 50, "total_bounces": 6}], "threshold": 5}})
    api.answers[("POST", "/v1/api/mailboxes/list")] = (200, {"error": False, "mailboxes": [MAILBOX, {**MAILBOX, "uid": "mb_2", "username": "sam"}]})
    outcome, out, _ = _run(_adapter(), "inboxkit.health", {"period": 14, "bounce_threshold": 5})
    assert outcome.kind == "succeeded"
    assert [c["params"] for c in api.seen[:3]] == [{"period": 14}, {"page": 1, "limit": 50}, {"threshold": 5, "limit": 50}]
    assert api.seen[3]["json"] == {"page": 1, "limit": 2, "uids": ["mb_2", "mb_1"]}
    assert out["overview"]["sent"] == 900 and out["overview"]["replies"] == 27 and out["period_days"] == 14
    assert out["mailboxes"][0]["email"] == "jane@acme-mail.com" and out["high_bounce"][0]["email"] == "sam@acme-mail.com"
    for bad in ({"period": 0}, {"period": 91}, {"bounce_threshold": 0}, {"bounce_threshold": True}):
        with pytest.raises(Err):
            _adapter().validate_input("inboxkit.health", bad)


def test_placement_lists_tests_or_reads_one(api):
    test = {"test_code": "IPT-ABC123", "test_name": "weekly", "status": "completed",
            "summary": {"overallScore": 82, "totalPrimary": 9, "totalSpam": 2}, "sender_mailboxes": [{"email": "jane@acme-mail.com"}]}
    api.answers[("GET", "/v1/api/inbox-placement/tests")] = (200, {"success": True, "tests": [test], "pagination": {"total": 1}})
    api.answers[("GET", "/v1/api/inbox-placement/tests/IPT-ABC123")] = (200, {"success": True, "test": {**test, "results": [
        {"receiverEmail": "seed@gmail.com", "receiverType": "gmail", "senders": [{"senderEmail": "jane@acme-mail.com", "placement": "spam"}]}]}})
    outcome, out, _ = _run(_adapter(workspaces=(WS1, WS2)), "inboxkit.placement", {})
    assert outcome.kind == "succeeded" and out["tests"][0]["score"] == 82 and "X-Workspace-Id" not in api.seen[-1]["headers"]
    outcome, out, _ = _run(_adapter(), "inboxkit.placement", {"test_code": "IPT-ABC123"})
    assert out["test"]["spam"] == 2 and out["placements"] == [{"receiver": "seed@gmail.com", "receiver_type": "gmail",
                                                                "sender": "jane@acme-mail.com", "placement": "spam"}]
    for bad in ("../account", "a/b", "x?y=1", "%2e%2e"):
        with pytest.raises(Err):
            _adapter().validate_input("inboxkit.placement", {"test_code": bad})


def test_monitoring_reads_domains_and_open_alerts(api):
    api.answers[("POST", "/v1/api/infra-guard/list")] = (200, {"error": False, "subscriptions": [
        {"domain_name": "acme-mail.com", "status": "active", "blacklist_status": "critical", "dns_watchdog_status": "healthy",
         "bounce_status": "warning", "health_score": 61}]})
    api.answers[("POST", "/v1/api/infra-guard/alerts")] = (200, {"error": False, "alerts": [
        {"domain_name": "acme-mail.com", "alert_type": "blacklist_detected", "severity": "critical", "title": "Listed", "status": "active"}]})
    outcome, out, _ = _run(_adapter(), "inboxkit.monitoring", {"severity": "critical"})
    assert outcome.kind == "succeeded" and out["domains"][0]["blacklist"] == "critical" and out["alerts"][0]["type"] == "blacklist_detected"
    assert api.seen[-1]["json"] == {"page": 1, "limit": 50, "status": "active", "severity": "critical"}
    api.answers[("POST", "/v1/api/infra-guard/list")] = (200, {"error": False, "subscriptions": []})
    api.answers[("POST", "/v1/api/infra-guard/alerts")] = (200, {"error": False, "alerts": []})
    assert _run(_adapter(), "inboxkit.monitoring", {})[0].kind == "no_match"


def test_a_rotated_key_marks_the_connection_and_a_reconnect_starts_clean(api):
    api.answers[("POST", "/v1/api/mailboxes/list")] = (401, {"error": True, "message": "Invalid API Key"})
    a = _adapter()
    store = a.context["resources"]
    outcome, _, _ = _run(a, "inboxkit.mailboxes", {})
    assert outcome.kind == "provider_error" and "rotated or deleted" in outcome.detail and "inboxkit.account" in outcome.detail
    assert store.get(IK.KIND, "main")["meta"]["status"] == "REVOKED"
    sent = len(api.seen)
    outcome, _, _ = _run(a, "inboxkit.mailboxes", {})
    assert "not active (REVOKED)" in outcome.detail and len(api.seen) == sent
    out = _run(a, "inboxkit.account", {"name": "main"})[1]
    assert out["status"] == "PENDING" and out["account_id"] != "kc_1" and out["connect_url"]
    assert not store.sealed


def test_inboxkit_errors_read_as_what_they_are(api):
    a = _adapter()
    api.answers[("POST", "/v1/api/mailboxes/list")] = (200, {"error": True, "message": "Workspace not found"})
    outcome, _, resp = _run(a, "inboxkit.mailboxes", {})
    assert resp.status_code == 400 and outcome.kind == "provider_error" and "Workspace not found" in outcome.detail
    api.answers[("POST", "/v1/api/mailboxes/list")] = (429, {"message": "slow down"})
    assert _run(a, "inboxkit.mailboxes", {})[0].kind == "provider_rate_limited"

    def timeout(kw):
        raise httpx.ReadTimeout("slow")
    api.answers[("POST", "/v1/api/mailboxes/list")] = timeout
    assert _run(a, "inboxkit.mailboxes", {})[0].kind == "provider_timeout"

    def down(kw):
        raise httpx.ConnectError("no route")
    api.answers[("POST", "/v1/api/mailboxes/list")] = down
    outcome, _, _ = _run(a, "inboxkit.mailboxes", {})
    assert outcome.kind == "provider_error" and "could not be reached" in outcome.detail


def test_a_key_that_no_longer_opens_is_said_plainly(api, vault, monkeypatch):
    a = _adapter()
    monkeypatch.setattr(vault, "provider_keys_secret", "z" * 48)
    outcome, _, _ = _run(a, "inboxkit.mailboxes", {})
    assert outcome.kind == "provider_error" and "can no longer be opened" in outcome.detail and not api.seen


def test_disconnect_deletes_the_key_with_the_connection(api):
    a = _adapter()
    store = a.context["resources"]
    outcome, out, _ = _run(a, "inboxkit.account", {"name": "main", "disconnect": True})
    assert outcome.detail == "disconnected" and out["status"] == "DISCONNECTED" and "stored key deleted" in out["next_step"]
    assert not store.sealed and not store.list(IK.KIND) and not api.seen


def test_the_adapter_can_only_read(api):
    a = _adapter()
    row = a.context["resources"].get(IK.KIND, "main")
    a._key = KEYED.Secret(KEY)
    for method, path in (("POST", "/v1/api/mailboxes/buy"), ("POST", "/v1/api/billing/wallet/add-credits"),
                         ("DELETE", "/v1/api/mailboxes/list"), ("GET", "/v1/api/mailboxes/credentials"),
                         ("POST", "/v1/api/dns/repair"), ("POST", "/v1/api/inbox-placement/tests"),
                         ("GET", "/v1/api/inbox-placement/tests/x/../../account")):
        with pytest.raises(Err):
            a.call(row, method, path)
    assert not api.seen
    for cap, paths in IK.ENDPOINTS.items():
        for path in paths:
            assert any(p == path for _, p in IK.READS) or path.endswith("/{testCode}"), (cap, path)
    spending = ("buy", "order", "billing", "wallet", "cancel", "credentials", "totp", "repair", "export", "forwarding", "prewarm")
    assert not [p for _, p in IK.READS if any(word in p for word in spending)]


def test_wired_dark():
    assert PROVIDERS["inboxkit"]["account"] == "pending" and provider_status("inboxkit") == "ready"
    assert set(PROVIDERS["inboxkit"]["capabilities"]) == set(IK.ENDPOINTS) == set(IK.PRICING)
    for cap in IK.ENDPOINTS:
        assert not is_listed(cap) and effective_status(cap) == "coming_soon"
        assert IK.PRICING[cap] == {"base": 0, "per_result": 0}
    assert IK.VERIFIED == set()
    loops = importlib.import_module("app.loops")
    assert "inboxkit.account" in loops.REFUSED
    registry = importlib.import_module("app.adapters")
    credentialed = registry.LIVE_ADAPTERS["inboxkit"][2]
    S = type("S", (), {})
    for value, on in (("", False), ("short", False), ("k" * 32, True)):
        s = S()
        s.provider_keys_secret = value
        assert credentialed(s) is on


@pytest.fixture
def page(monkeypatch, request):
    monkeypatch.setenv("PROVIDER_KEYS_SECRET", MASTER)
    monkeypatch.setenv("PUBLIC_API_URL", "http://testserver")
    client = request.getfixturevalue("client")
    code = client.post("/v1/auth/request-code", json={"email": "owner@example.com"}).json()["dev_code"]
    r = client.post("/v1/auth/verify-code", json={"email": "owner@example.com", "code": code, "organization_name": "Acme <b>GTM</b>"})
    assert r.status_code == 200, r.text
    m = type("M", (), {name: importlib.import_module(f"app.{name}") for name in ("db", "models", "executor", "keyvault")})
    m.ik = importlib.import_module("app.adapters.inboxkit")
    m.keyed = m.ik.keyed
    db = m.db.SessionLocal()
    org = db.query(m.models.Organization).filter(m.models.Organization.name.like("Acme%")).one().id
    db.close()
    answers = {"/v1/api/account": (200, {"uid": "team_9", "team": "Acme Outbound", "admin_email": "owner@example.com"}),
               "/v1/api/workspaces/list": (200, {"error": False, "workspaces": [WS1]})}
    seen = []

    def fake(method, url, **kw):
        request_ = httpx.Request(method, url)
        next(kw["auth"].auth_flow(request_))
        seen.append((method, url, request_.headers.get("Authorization")))
        return _R(*answers.get(url[len(BASE):], (404, {})))
    monkeypatch.setattr(m.keyed, "send", fake)
    yield type("P", (), {"client": client, "m": m, "org": org, "answers": answers, "seen": seen})
    importlib.import_module("app.config").get_settings.cache_clear()


def _link(p, name="main", **payload):
    db = p.m.db.SessionLocal()
    try:
        a = p.m.ik.InboxKitAdapter(0)
        a.context = {"organization_id": p.org, "resources": p.m.executor.ResourceStore(db, p.org, "inboxkit")}
        checked = a.validate_input("inboxkit.account", {"name": name, **payload})
        out = a.normalize("inboxkit.account", a.execute("inboxkit.account", checked, None))
        return out["connect_url"].replace("http://testserver", ""), out["account_id"]
    finally:
        db.close()


def _state(p, name="main"):
    db = p.m.db.SessionLocal()
    try:
        row = db.query(p.m.models.OrganizationResource).filter_by(organization_id=p.org, provider="inboxkit", name=name).first()
        keys = db.query(p.m.models.ProviderKey).filter_by(organization_id=p.org).all()
        return (dict(row.meta) if row else None), [(k.connection_id, k.sealed, k.hint) for k in keys]
    finally:
        db.close()


def test_the_page_names_the_workspace_and_stores_a_checked_key_sealed(page):
    path, connection = _link(page)
    r = page.client.get(path)
    assert r.status_code == 200 and "Connect InboxKit" in r.text and 'type="password"' in r.text
    assert "Acme &lt;b&gt;GTM&lt;/b&gt;" in r.text and "<b>GTM</b>" not in r.text
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"

    r = page.client.post(path, data={"api_key": f"  {KEY}\n"})
    assert r.status_code == 200 and "InboxKit is connected" in r.text and KEY not in r.text
    assert [s[2] for s in page.seen] == [f"Bearer {KEY}"] * 2
    meta, keys = _state(page)
    assert meta["status"] == "OK" and meta["team"] == "Acme Outbound" and meta["key_hint"] == "WXYZ"
    assert meta["workspaces"] == [WS1] and "connect_url" not in meta and "admin_email" not in json.dumps(meta)
    assert KEY not in json.dumps(meta)
    assert len(keys) == 1 and keys[0][0] == connection and keys[0][2] == "WXYZ" and KEY not in keys[0][1]
    assert page.m.keyvault.unseal(keys[0][1], f"{page.org}|inboxkit|{connection}") == KEY

    again = page.client.get(path)
    assert "InboxKit is connected" in again.text and "api_key" not in again.text
    page.client.post(path, data={"api_key": "another-key-0123456789"})
    assert _state(page)[1] == keys

    page.answers["/v1/api/mailboxes/list"] = (200, {"error": False, "mailboxes": [MAILBOX], "total": 1, "pages": 1})
    db = page.m.db.SessionLocal()
    try:
        a = page.m.ik.InboxKitAdapter(0)
        a.context = {"organization_id": page.org, "resources": page.m.executor.ResourceStore(db, page.org, "inboxkit")}
        resp = a.execute("inboxkit.mailboxes", a.validate_input("inboxkit.mailboxes", {}), None)
        assert a.classify("inboxkit.mailboxes", resp).kind == "succeeded" and page.seen[-1][2] == f"Bearer {KEY}"
        assert a.normalize("inboxkit.mailboxes", resp)["mailboxes"][0]["email"] == "jane@acme-mail.com"
        a.execute("inboxkit.account", a.validate_input("inboxkit.account", {"name": "main", "disconnect": True}), None)
    finally:
        db.close()
    assert _state(page) == (None, [])


def test_a_refused_or_unchecked_key_is_not_stored(page):
    path, _ = _link(page)
    page.answers["/v1/api/account"] = (401, {"error": True})
    r = page.client.post(path, data={"api_key": KEY})
    assert r.status_code == 400 and "refused this key" in r.text and KEY not in r.text
    page.answers["/v1/api/account"] = (502, {})
    r = page.client.post(path, data={"api_key": KEY})
    assert r.status_code == 502 and "Nothing was stored" in r.text
    for junk in ("", "has a space", "x" * 5000):
        assert page.client.post(path, data={"api_key": junk}).status_code == 400
    meta, keys = _state(page)
    assert meta["status"] == "PENDING" and meta["attempts"] == 2 and keys == []


def test_a_link_takes_a_few_tries_then_is_spent(page):
    path, _ = _link(page)
    page.answers["/v1/api/account"] = (401, {})
    for _ in range(page.m.keyed.MAX_ATTEMPTS):
        assert page.client.post(path, data={"api_key": KEY}).status_code == 400
    page.answers["/v1/api/account"] = (200, {"uid": "t", "team": "T"})
    r = page.client.post(path, data={"api_key": KEY})
    assert r.status_code == 429 and "Too many keys" in r.text and _state(page)[1] == []






def test_the_api_does_not_run_it_while_dark(monkeypatch, request):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "1")
    page = request.getfixturevalue("page")
    code = page.client.post("/v1/auth/request-code", json={"email": "owner@example.com"}).json()["dev_code"]
    token = page.client.post("/v1/auth/verify-code", json={"email": "owner@example.com", "code": code}).json()["session_token"]
    for cap in ("inboxkit.accounts", "inboxkit.account", "inboxkit.mailboxes"):
        r = page.client.post("/v1/run", json={"capability": cap, "input": {}}, headers={"Authorization": f"Bearer {token}"})
        assert r.status_code >= 400 and "coming_soon" in r.text, r.text
    assert "inboxkit" not in page.client.get("/v1/catalog/capabilities").text
    assert not page.seen
