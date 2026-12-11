
import importlib
import json
from datetime import date, datetime, timezone

import pytest

from app.catalog import CAPABILITIES, PROVIDERS, effective_status, is_listed, provider_status

BASE = "https://backend.composio.dev/api/v3.1"
ORG = "org_ABC123xyz"
SC, GA = "app.adapters.searchconsole", "app.adapters.googleanalytics"
Err = importlib.import_module("app.errors").ApiError


class _Store:
    def __init__(self):
        self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


def _adapter(module=SC, accounts=(), org=ORG):
    mod = importlib.import_module(module)
    a = getattr(mod, "SearchConsoleAdapter" if module == SC else "GoogleAnalyticsAdapter")(0)
    store = _Store()
    for name, ext, meta in accounts:
        store.put(mod.KIND, name, ext, meta)
    a.context = {"organization_id": org, "resources": store}
    return a


def _ok(toolkit, name="main", who="jane@acme.com"):
    return {"status": "OK", "user_id": f"{ORG}:{toolkit}:{name}", "google_account": who, "connected_at": "2026-11-30T10:00:00Z"}


SC_OK, GA_OK = _ok("google_search_console"), _ok("google_analytics")


class _R:
    def __init__(self, code, body):
        self.status_code, self._b, self.content, self.text = code, body, b"x", json.dumps(body)
    def json(self): return self._b


def _wire(monkeypatch, handler):
    c = importlib.import_module("app.adapters.composio")
    monkeypatch.setattr(c.get_settings(), "composio_api_key", "ak_test")
    monkeypatch.setattr(c.get_settings(), "composio_base_url", BASE)
    calls = []

    def fake(method, url, **kw):
        assert url.startswith(BASE) and kw["headers"]["x-api-key"] == "ak_test"
        path = url[len(BASE):]
        calls.append((method, path, kw.get("json")))
        return _R(*handler(method, path, kw.get("json")))
    monkeypatch.setattr(c, "send", fake)
    return calls


def _google(monkeypatch, answers):
    seen = []

    def handler(method, path, body):
        assert (method, path) == ("POST", "/tools/execute/proxy"), (method, path)
        seen.append(body)
        answer = answers[(body["method"], body["endpoint"])]
        status, data = answer(body) if callable(answer) else answer
        return 200, {"status": status, "data": data}
    _wire(monkeypatch, handler)
    return seen


def _run(a, capability, payload):
    resp = a.execute(capability, a.validate_input(capability, payload), None)
    return a.classify(capability, resp), a.normalize(capability, resp), resp


def _today(monkeypatch, day: date):
    g = importlib.import_module("app.adapters.googleapi")

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(g, "datetime", _Clock)


def test_both_providers_are_live_and_listed():
    adapters, loops = importlib.import_module("app.adapters"), importlib.import_module("app.loops")
    for slug, module, caps in (("searchconsole", SC, {"accounts", "account", "sites", "performance"}),
                               ("googleanalytics", GA, {"accounts", "account", "properties", "report"})):
        mod = importlib.import_module(module)
        names = {f"{slug}.{c}" for c in caps}
        assert set(mod.ENDPOINTS) == names == set(PROVIDERS[slug]["capabilities"]) == adapters.wired_capabilities(slug)
        assert slug in adapters.LIVE_ADAPTERS
        assert mod.VERIFIED == (names if slug == "searchconsole" else {f"{slug}.account", f"{slug}.accounts"})
        assert provider_status(slug) == "live"
        for cap in names:
            assert effective_status(cap) == "live" and is_listed(cap)
            assert mod.PRICING[cap]["base"] == 0 and CAPABILITIES[cap]["offers"][0] ["price_micro"] == 0
            assert "—" not in json.dumps(CAPABILITIES[cap], ensure_ascii=False)
        assert f"{slug}.account" in loops.REFUSED


def test_sandbox_answers_carry_every_documented_field():
    mock = importlib.import_module("app.adapters.mock").MockAdapter
    for cap in [c for c in CAPABILITIES if c.split(".")[0] in ("searchconsole", "googleanalytics")]:
        out = mock(cap.split(".")[0], 0)._fabricate(cap, {"dimensions": ["date"], "metrics": ["sessions"]})
        assert set(CAPABILITIES[cap]["output_fields"]) <= set(out), cap






def test_disconnect_removes_the_row_only_once_it_is_gone_upstream(monkeypatch):
    answer = {"code": 500}

    def handler(method, path, body):
        assert (method, path) == ("DELETE", "/connected_accounts/ca_1")
        return answer["code"], {"error": {"message": "try later", "slug": "Internal"}} if answer["code"] >= 400 else {}
    _wire(monkeypatch, handler)
    a = _adapter(GA, accounts=[("main", "ca_1", GA_OK)])
    o, _, _ = _run(a, "googleanalytics.account", {"name": "main", "disconnect": True})
    assert o.kind == "provider_error" and "try later" in o.detail
    assert a.context["resources"].get("googleanalytics_account", "main")
    answer["code"] = 204
    o, out, _ = _run(a, "googleanalytics.account", {"disconnect": True})
    assert o.kind == "succeeded" and o.detail == "disconnected" and out["status"] == "DISCONNECTED" and out["count"] == 0
    assert "Google Analytics" in out["next_step"] and a.context["resources"].list("googleanalytics_account") == []




def test_a_connection_that_is_not_approved_or_was_withdrawn_says_so(monkeypatch):
    def handler(method, path, body):
        if (method, path) == ("GET", "/connected_accounts/ca_1"):
            return 200, {"status": "INITIATED"}
        if (method, path) == ("POST", "/tools/execute/proxy"):
            return 200, {"status": 401, "data": {"error": {"code": 401, "message": "Invalid Credentials", "status": "UNAUTHENTICATED"}}}
        raise AssertionError((method, path))
    _wire(monkeypatch, handler)
    waiting = _adapter(accounts=[("main", "ca_1", {"status": "PENDING", "connect_url": "https://connect.composio.dev/link/ln_1"})])
    o, _, resp = _run(waiting, "searchconsole.sites", {})
    assert resp.status_code == 409 and o.kind == "provider_error" and "not active (PENDING)" in o.detail and "searchconsole.account" in o.detail

    live = _adapter(accounts=[("main", "ca_2", SC_OK)])
    o, _, _ = _run(live, "searchconsole.sites", {})
    assert o.kind == "provider_error" and "reconnect" in o.detail and not o.billable
    assert live.context["resources"].get("searchconsole_account", "main")["meta"]["status"] == "REVOKED"


def test_the_connection_layers_own_refusals_are_named(monkeypatch):
    answer = {}
    _wire(monkeypatch, lambda *_: answer["value"])
    a = _adapter(accounts=[("main", "ca_1", SC_OK)])
    answer["value"] = (401, {"error": {"message": "Invalid API key", "slug": "APIKey_InvalidAPIKey"}})
    o, _, _ = _run(a, "searchconsole.sites", {})
    assert o.kind == "provider_error" and "composio rejected the platform key" in o.detail and "Invalid API key" in o.detail
    answer["value"] = (429, {"error": {"message": "slow down"}})
    assert _run(a, "searchconsole.sites", {})[0].kind == "provider_rate_limited"




SITES = {"siteEntry": [
    {"siteUrl": "sc-domain:acme.com", "permissionLevel": "siteOwner"},
    {"siteUrl": "https://www.acme.com/", "permissionLevel": "siteFullUser"},
    {"siteUrl": "http://acme.com/", "permissionLevel": "siteRestrictedUser"},
    {"siteUrl": "https://shop.other.io/", "permissionLevel": "siteFullUser"},
    {"siteUrl": "https://pending.example/", "permissionLevel": "siteUnverifiedUser"},
]}
SITES_URL = "https://www.googleapis.com/webmasters/v3/sites"


def test_sites_lists_what_the_connection_can_read(monkeypatch):
    seen = _google(monkeypatch, {("GET", SITES_URL): (200, SITES)})
    a = _adapter(accounts=[("main", "ca_1", SC_OK)])
    o, out, _ = _run(a, "searchconsole.sites", {})
    assert o.kind == "succeeded" and out["count"] == 4 and out["account"] == "main" and out["google_account"] == "jane@acme.com"
    assert out["sites"][0] == {"site": "sc-domain:acme.com", "type": "domain", "domain": "acme.com", "permission": "owner"}
    assert {s["site"] for s in out["sites"]} == {"sc-domain:acme.com", "https://www.acme.com/", "http://acme.com/", "https://shop.other.io/"}
    assert "1 unverified property is left out" in out["note"]
    assert seen == [{"connected_account_id": "ca_1", "user_id": f"{ORG}:google_search_console:main", "endpoint": SITES_URL, "method": "GET"}]


def test_a_bare_domain_means_its_domain_property_then_its_url_prefix():
    m = importlib.import_module(SC)
    sites = [s for s in map(m.site_row, SITES["siteEntry"]) if s]
    assert m.pick_site("acme.com", sites)["site"] == "sc-domain:acme.com"
    assert m.pick_site("WWW.Acme.com/", sites)["site"] == "sc-domain:acme.com"
    assert m.pick_site("shop.other.io", sites)["site"] == "https://shop.other.io/"
    no_domain = [s for s in sites if s["type"] != "domain"]
    assert m.pick_site("acme.com", no_domain)["site"] == "https://www.acme.com/"
    assert m.pick_site("nope.com", sites) is None
    assert m.is_site_id("sc-domain:acme.com") and m.is_site_id("https://acme.com/") and not m.is_site_id("acme.com")


def test_performance_request_and_rows(monkeypatch):
    query_url = "https://www.googleapis.com/webmasters/v3/sites/sc-domain%3Aacme.com/searchAnalytics/query"
    rows = {"rows": [{"keys": ["acme pricing", "https://acme.com/pricing"], "clicks": 120, "impressions": 2400, "ctr": 0.05, "position": 3.2499},
                     {"keys": ["acme alternative", "https://acme.com/vs"], "clicks": 12.0, "impressions": 900, "ctr": 0.013333, "position": 11.04}]}
    seen = _google(monkeypatch, {("POST", query_url): (200, rows)})
    a = _adapter(accounts=[("main", "ca_1", SC_OK)])
    o, out, _ = _run(a, "searchconsole.performance", {
        "site": "sc-domain:acme.com", "dimensions": ["query", "page"], "start_date": "2026-10-01", "end_date": "2026-10-31",
        "search_type": "google_news", "limit": 2, "offset": 4,
        "filters": [{"dimension": "page", "expression": "/blog/"}, {"dimension": "query", "operator": "not_regex", "expression": "^acme"}]})
    assert o.kind == "succeeded" and o.billable
    assert len(seen) == 1 and seen[0]["method"] == "POST" and seen[0]["endpoint"] == query_url
    assert seen[0]["body"] == {
        "startDate": "2026-10-01", "endDate": "2026-10-31", "dimensions": ["query", "page"], "type": "googleNews",
        "rowLimit": 2, "startRow": 4,
        "dimensionFilterGroups": [{"groupType": "and", "filters": [
            {"dimension": "page", "operator": "contains", "expression": "/blog/"},
            {"dimension": "query", "operator": "excludingRegex", "expression": "^acme"}]}]}
    assert out["rows"] == [
        {"query": "acme pricing", "page": "https://acme.com/pricing", "clicks": 120, "impressions": 2400, "ctr": 0.05, "position": 3.2},
        {"query": "acme alternative", "page": "https://acme.com/vs", "clicks": 12, "impressions": 900, "ctr": 0.0133, "position": 11.0}]
    assert out["site"] == "sc-domain:acme.com" and out["count"] == 2 and out["dimensions"] == ["query", "page"]
    assert (out["start_date"], out["end_date"], out["search_type"]) == ("2026-10-01", "2026-10-31", "google_news")
    assert "offset 6" in out["note"]






def test_googles_refusals_read_as_what_to_do(monkeypatch):
    url = "https://www.googleapis.com/webmasters/v3/sites/sc-domain%3Aacme.com/searchAnalytics/query"
    answer = {}
    _google(monkeypatch, {("POST", url): lambda _: answer["value"]})
    a = _adapter(accounts=[("main", "ca_1", SC_OK)])
    payload = {"site": "sc-domain:acme.com", "start_date": "2026-10-01", "end_date": "2026-10-31"}
    answer["value"] = (403, {"error": {"code": 403, "message": "User does not have sufficient permission for site 'sc-domain:acme.com'.", "status": "PERMISSION_DENIED"}})
    o, _, _ = _run(a, "searchconsole.performance", payload)
    assert o.kind == "provider_error" and "sufficient permission" in o.detail and "the site sc-domain:acme.com" in o.detail
    answer["value"] = (429, {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}})
    assert _run(a, "searchconsole.performance", payload)[0].kind == "provider_rate_limited"
    answer["value"] = (400, {"error": {"code": 400, "message": "Invalid value at 'start_date'", "status": "INVALID_ARGUMENT"}})
    o, _, _ = _run(a, "searchconsole.performance", payload)
    assert o.kind == "provider_error" and "Invalid value at 'start_date' (INVALID_ARGUMENT)" in o.detail
    answer["value"] = (404, {"error": {"code": 404, "message": "Not found"}})
    assert "does not know the site" in _run(a, "searchconsole.performance", payload)[0].detail


SUMMARIES_URL = "https://analyticsadmin.googleapis.com/v1beta/accountSummaries"
SUMMARIES = {"accountSummaries": [
    {"displayName": "Acme Inc", "propertySummaries": [
        {"property": "properties/111111", "displayName": "acme.com"},
        {"property": "properties/222222", "displayName": "Acme App"},
        {"property": "properties/", "displayName": "broken"}]},
    {"displayName": "Other", "propertySummaries": [{"property": "properties/333333", "displayName": "other.io"}]},
]}


def test_properties_lists_what_the_connection_can_read(monkeypatch):
    seen = _google(monkeypatch, {("GET", SUMMARIES_URL): (200, SUMMARIES)})
    a = _adapter(GA, accounts=[("main", "ca_1", GA_OK)])
    o, out, _ = _run(a, "googleanalytics.properties", {})
    assert o.kind == "succeeded" and out["count"] == 3 and out["google_account"] == "jane@acme.com" and out["note"] == ""
    assert out["properties"][0] == {"property": "properties/222222", "property_id": "222222", "name": "Acme App", "account": "Acme Inc"}
    assert seen[0]["parameters"] == [{"name": "pageSize", "value": "200", "type": "query"}]
    assert seen[0]["user_id"] == f"{ORG}:google_analytics:main" and seen[0]["connected_account_id"] == "ca_1"


def test_report_request_and_rows(monkeypatch):
    report_url = "https://analyticsdata.googleapis.com/v1beta/properties/111111:runReport"
    answer = {
        "dimensionHeaders": [{"name": "date"}, {"name": "sessionDefaultChannelGroup"}],
        "metricHeaders": [{"name": "sessions", "type": "TYPE_INTEGER"}, {"name": "activeUsers", "type": "TYPE_INTEGER"}, {"name": "engagementRate", "type": "TYPE_FLOAT"}],
        "rows": [{"dimensionValues": [{"value": "20261001"}, {"value": "Organic Search"}], "metricValues": [{"value": "120"}, {"value": "98"}, {"value": "0.61234567"}]},
                 {"dimensionValues": [{"value": "20261002"}, {"value": "Direct"}], "metricValues": [{"value": "40"}, {"value": "31"}, {"value": "0.5"}]}],
        "totals": [{"dimensionValues": [{"value": "RESERVED_TOTAL"}, {"value": "RESERVED_TOTAL"}], "metricValues": [{"value": "160"}, {"value": "129"}, {"value": "0.58"}]}],
        "rowCount": 62, "metadata": {"currencyCode": "EUR", "timeZone": "Europe/Lisbon"}}
    seen = _google(monkeypatch, {("POST", report_url): (200, answer)})
    a = _adapter(GA, accounts=[("main", "ca_1", GA_OK)])
    o, out, _ = _run(a, "googleanalytics.report", {
        "property": "properties/111111", "metrics": ["sessions", "users", "engagement_rate"], "dimensions": ["date", "channel"],
        "start_date": "2026-10-01", "end_date": "2026-10-31", "limit": 2,
        "filters": [{"dimension": "channel", "operator": "not_equals", "value": "Paid Search"}, {"dimension": "country", "value": "France"}]})
    assert o.kind == "succeeded" and len(seen) == 1 and seen[0]["endpoint"] == report_url
    assert seen[0]["body"] == {
        "dateRanges": [{"startDate": "2026-10-01", "endDate": "2026-10-31"}],
        "metrics": [{"name": "sessions"}, {"name": "activeUsers"}, {"name": "engagementRate"}],
        "dimensions": [{"name": "date"}, {"name": "sessionDefaultChannelGroup"}],
        "limit": 2, "offset": 0, "metricAggregations": ["TOTAL"],
        "orderBys": [{"desc": False, "dimension": {"dimensionName": "date"}}],
        "dimensionFilter": {"andGroup": {"expressions": [
            {"notExpression": {"filter": {"fieldName": "sessionDefaultChannelGroup", "stringFilter": {"matchType": "EXACT", "value": "Paid Search", "caseSensitive": False}}}},
            {"filter": {"fieldName": "country", "stringFilter": {"matchType": "EXACT", "value": "France", "caseSensitive": False}}}]}}}
    assert out["rows"] == [{"date": "2026-10-01", "channel": "Organic Search", "sessions": 120, "users": 98, "engagement_rate": 0.6123},
                           {"date": "2026-10-02", "channel": "Direct", "sessions": 40, "users": 31, "engagement_rate": 0.5}]
    assert out["totals"] == {"sessions": 160, "users": 129, "engagement_rate": 0.58}
    assert out["count"] == 2 and out["total_rows"] == 62 and "offset 2" in out["note"]
    assert (out["property"], out["timezone"], out["currency"]) == ("properties/111111", "Europe/Lisbon", "EUR")
    assert out["metrics"] == ["sessions", "users", "engagement_rate"] and out["dimensions"] == ["date", "channel"]






def test_analytics_refusals_name_the_property(monkeypatch):
    url = "https://analyticsdata.googleapis.com/v1beta/properties/111111:runReport"
    _google(monkeypatch, {("POST", url): (403, {"error": {"code": 403, "message": "User does not have sufficient permissions for this property.", "status": "PERMISSION_DENIED"}})})
    a = _adapter(GA, accounts=[("main", "ca_1", GA_OK)])
    o, _, _ = _run(a, "googleanalytics.report", {"property": "111111", "start_date": "2026-10-01", "end_date": "2026-10-31"})
    assert o.kind == "provider_error" and "the property properties/111111" in o.detail and "sufficient permissions" in o.detail


def test_a_link_too_old_to_open_is_replaced_not_handed_out_again(monkeypatch):
    minted = []

    def handler(method, path, body):
        if (method, path) == ("POST", "/tool_router/session"):
            return 201, {"session_id": f"trs_{len(minted) + 1}"}
        if method == "POST" and path.endswith("/link"):
            minted.append(path)
            return 201, {"redirect_url": f"https://connect.composio.dev/link/ln_{len(minted)}", "connected_account_id": f"ca_{len(minted)}"}
        if method == "GET" and path.startswith("/connected_accounts/"):
            return 200, {"status": "INITIATED"}
        if method == "DELETE" and path.startswith("/connected_accounts/"):
            return 204, {}
        raise AssertionError((method, path))
    calls = _wire(monkeypatch, handler)
    a = _adapter()
    _, first, _ = _run(a, "searchconsole.account", {"name": "main"})
    assert first["connect_url"].endswith("ln_1") and "lasts a few minutes" in first["next_step"]
    _, again, _ = _run(a, "searchconsole.account", {"name": "main"})
    assert again["connect_url"].endswith("ln_1") and len(minted) == 1

    store = a.context["resources"]
    row = store.get("searchconsole_account", "main")
    store.put("searchconsole_account", "main", row["external_id"], {**row["meta"], "link_at": "2026-11-30T10:00:00Z"})
    _, listed, _ = _run(a, "searchconsole.accounts", {})
    assert listed["accounts"][0]["status"] == "PENDING" and listed["accounts"][0]["connect_url"] == ""
    assert "no longer opens" in listed["next_step"] and "searchconsole.account" in listed["next_step"]
    _, reported, _ = _run(a, "searchconsole.account", {})
    assert reported["connect_url"] == "" and "no longer opens" in reported["next_step"] and len(minted) == 1

    calls.clear()
    o, fresh, _ = _run(a, "searchconsole.account", {"name": "main"})
    assert o.detail == "connect link issued" and fresh["connect_url"].endswith("ln_2") and fresh["account_id"] == "ca_2"
    assert ("DELETE", "/connected_accounts/ca_1") in [c[:2] for c in calls] and len(minted) == 2
    connected = importlib.import_module("app.adapters.connected")
    assert not connected.link_is_fresh({}) and not connected.link_is_fresh({"link_at": "not a date"})
    assert connected.link_is_fresh({"link_at": connected.now()})
