
import importlib
import json
from datetime import datetime, timezone

import pytest

from app.catalog import PROVIDERS, effective_status, is_listed

BASE = "https://backend.composio.dev/api/v3.1"
ORG = "org_ABC123xyz"
Err = importlib.import_module("app.errors").ApiError
SLACK = importlib.import_module("app.adapters.slack")
TEAMS = importlib.import_module("app.adapters.teams")
JIRA = importlib.import_module("app.adapters.jira")
SF = importlib.import_module("app.adapters.salesforce")
LIA = importlib.import_module("app.adapters.linkedinads")
APPS = {"slack": SLACK, "teams": TEAMS, "jira": JIRA, "salesforce": SF, "linkedinads": LIA}


class _Store:
    def __init__(self):
        self.rows = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


def _adapter(mod, cls, **meta):
    a = getattr(mod, cls)(0)
    store = _Store()
    store.put(mod.KIND, "main", "ca_1", {"status": "OK", "user_id": f"{ORG}:{mod.TOOLKIT}:main",
                                         "connected_at": "2026-12-03T10:00:00Z", **meta})
    a.context = {"organization_id": ORG, "resources": store}
    return a


class _R:
    def __init__(self, code, body):
        self.status_code, self._b, self.content, self.text = code, body, b"x", json.dumps(body)
    def json(self): return self._b


@pytest.fixture
def app(monkeypatch):
    c = SLACK.composio
    assert all(m.composio is c for m in APPS.values())
    monkeypatch.setattr(c.get_settings(), "composio_api_key", "ak_test")
    monkeypatch.setattr(c.get_settings(), "composio_base_url", BASE)
    seen, answers = [], {}

    def fake(method, url, **kw):
        assert (method, url) == ("POST", f"{BASE}/tools/execute/proxy")
        body = kw["json"]
        seen.append(body)
        key = (body["method"], body["endpoint"])
        if key not in answers:
            return _R(200, {"status": 404, "data": {"message": "not found"}})
        answer = answers[key]
        status, data = answer(body) if callable(answer) else answer
        return _R(200, {"status": status, "data": data})
    monkeypatch.setattr(c, "send", fake)

    g = LIA.googleapi

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(g, "datetime", _Clock)
    return type("A", (), {"seen": seen, "answers": answers})


def _run(a, capability, payload):
    resp = a.execute(capability, a.validate_input(capability, payload), None)
    return a.classify(capability, resp), a.normalize(capability, resp), resp


def _query(sent: dict) -> dict:
    return {p["name"]: p["value"] for p in sent.get("parameters") or [] if p["type"] == "query"}



CHANNELS = [{"id": "C01SALES", "name": "sales", "is_private": False, "is_member": True, "num_members": 12,
             "topic": {"value": "pipeline"}, "purpose": {"value": ""}},
            {"id": "C02MKTG", "name": "marketing", "is_private": True, "is_member": False, "num_members": 4}]


def test_slack_channels_follow_the_cursor_and_filter(app):
    pages = iter([(200, {"ok": True, "channels": CHANNELS[:1], "response_metadata": {"next_cursor": "dXNlcjpVMDYx"}}),
                  (200, {"ok": True, "channels": CHANNELS[1:], "response_metadata": {"next_cursor": ""}})])
    app.answers[("GET", f"{SLACK.API}/conversations.list")] = lambda body: next(pages)
    outcome, out, _ = _run(_adapter(SLACK, "SlackAdapter"), "slack.channels", {"member_only": True})
    assert _query(app.seen[1])["cursor"] == "dXNlcjpVMDYx" and _query(app.seen[0])["types"] == "public_channel,private_channel"
    assert outcome.kind == "succeeded" and [c["name"] for c in out["channels"]] == ["sales"]
    assert out["channels"][0] == {"channel_id": "C01SALES", "name": "sales", "private": False, "member": True, "members": 12,
                                  "topic": "pipeline", "purpose": ""}


def test_slack_message_by_name_posts_and_links(app):
    app.answers[("GET", f"{SLACK.API}/conversations.list")] = (200, {"ok": True, "channels": CHANNELS})
    app.answers[("POST", f"{SLACK.API}/chat.postMessage")] = (200, {"ok": True, "channel": "C01SALES", "ts": "1733228400.123456"})
    app.answers[("GET", f"{SLACK.API}/chat.getPermalink")] = (200, {"ok": True, "permalink": "https://acme.slack.com/archives/C01SALES/p1"})
    outcome, out, _ = _run(_adapter(SLACK, "SlackAdapter"), "slack.message",
                           {"channel": "#Sales", "text": "3 hot leads today", "thread_ts": "1733228000.000100"})
    post = app.seen[1]
    assert post["body"] == {"channel": "C01SALES", "text": "3 hot leads today", "unfurl_links": False, "unfurl_media": True,
                            "thread_ts": "1733228000.000100"}
    assert outcome.kind == "succeeded" and out["posted"] and out["ts"] == "1733228400.123456"
    assert out["permalink"].endswith("/p1") and out["channel"] == "sales"


def test_slack_ok_false_reads_as_the_error_it_means(app):
    app.answers[("POST", f"{SLACK.API}/chat.postMessage")] = (200, {"ok": False, "error": "not_in_channel"})
    outcome, _, _ = _run(_adapter(SLACK, "SlackAdapter"), "slack.message", {"channel": "C02MKTG", "text": "hi"})
    assert outcome.kind == "provider_error" and "not_in_channel" in outcome.detail


def test_slack_revoked_token_marks_the_connection(app):
    a = _adapter(SLACK, "SlackAdapter")
    app.answers[("POST", f"{SLACK.API}/chat.postMessage")] = (200, {"ok": False, "error": "token_revoked"})
    outcome, _, _ = _run(a, "slack.message", {"channel": "C02MKTG", "text": "hi"})
    assert outcome.kind == "provider_error" and "reconnect" in outcome.detail
    assert a.context["resources"].get(SLACK.KIND, "main")["meta"]["status"] == "REVOKED"


def test_slack_unknown_channel_name_is_refused_before_posting(app):
    app.answers[("GET", f"{SLACK.API}/conversations.list")] = (200, {"ok": True, "channels": CHANNELS})
    outcome, _, _ = _run(_adapter(SLACK, "SlackAdapter"), "slack.message", {"channel": "#nope", "text": "hi"})
    assert outcome.kind == "provider_error" and "#nope" in outcome.detail
    assert all(s["endpoint"].endswith("conversations.list") for s in app.seen)


def test_slack_identify_reads_auth_test(app):
    app.answers[("POST", f"{SLACK.API}/auth.test")] = (200, {"ok": True, "team": "Acme", "user": "jane", "url": "https://acme.slack.com/", "team_id": "T1"})
    assert SLACK.SlackAdapter(0)._identify("ca_1", "u") == {"team": "Acme", "user": "jane", "team_url": "https://acme.slack.com/", "team_id": "T1"}



TEAM = "11111111-2222-3333-4444-555555555555"
CHANNEL = "19:abc123@thread.tacv2"


def test_teams_channels_lists_each_team(app):
    app.answers[("GET", f"{TEAMS.API}/me/joinedTeams")] = (200, {"value": [{"id": TEAM, "displayName": "Sales"}]})
    app.answers[("GET", f"{TEAMS.API}/teams/{TEAM}/channels")] = (
        200, {"value": [{"id": CHANNEL, "displayName": "General", "membershipType": "standard", "webUrl": "https://teams.microsoft.com/l/channel/x"}]})
    outcome, out, _ = _run(_adapter(TEAMS, "TeamsAdapter"), "teams.channels", {})
    assert outcome.kind == "succeeded" and out["channels"] == 1
    assert out["teams"][0]["channels"][0] == {"channel_id": CHANNEL, "name": "General", "type": "standard",
                                              "url": "https://teams.microsoft.com/l/channel/x"}


def test_teams_message_by_names_posts_escaped_text(app):
    app.answers[("GET", f"{TEAMS.API}/me/joinedTeams")] = (200, {"value": [{"id": TEAM, "displayName": "Sales"}]})
    app.answers[("GET", f"{TEAMS.API}/teams/{TEAM}/channels")] = (200, {"value": [{"id": CHANNEL, "displayName": "General"}]})
    app.answers[("POST", f"{TEAMS.API}/teams/{TEAM}/channels/{CHANNEL}/messages")] = (201, {"id": "1733228400000", "webUrl": "https://teams/x"})
    outcome, out, _ = _run(_adapter(TEAMS, "TeamsAdapter"), "teams.message",
                           {"team": "sales", "channel": "general", "text": "<b>3</b> leads\nnew"})
    assert app.seen[-1]["body"] == {"body": {"contentType": "html", "content": "&lt;b&gt;3&lt;/b&gt; leads<br>new"}}
    assert outcome.kind == "succeeded" and out["message_id"] == "1733228400000" and out["team"] == "Sales"


def test_teams_reply_goes_to_the_replies_path(app):
    app.answers[("POST", f"{TEAMS.API}/teams/{TEAM}/channels/{CHANNEL}/messages/1733228400000/replies")] = (201, {"id": "1733228500000"})
    outcome, out, _ = _run(_adapter(TEAMS, "TeamsAdapter"), "teams.message",
                           {"team_id": TEAM, "channel_id": CHANNEL, "text": "<p>done</p>", "format": "html", "reply_to": "1733228400000"})
    assert len(app.seen) == 1 and app.seen[0]["body"]["body"]["content"] == "<p>done</p>"
    assert outcome.kind == "succeeded" and out["reply_to"] == "1733228400000"


def test_teams_graph_error_is_read(app):
    app.answers[("POST", f"{TEAMS.API}/teams/{TEAM}/channels/{CHANNEL}/messages")] = (
        403, {"error": {"code": "Forbidden", "message": "Missing role permissions"}})
    outcome, _, _ = _run(_adapter(TEAMS, "TeamsAdapter"), "teams.message", {"team_id": TEAM, "channel_id": CHANNEL, "text": "hi"})
    assert outcome.kind == "provider_error" and "Missing role permissions" in outcome.detail



def test_jira_identify_finds_the_path_prefix(app):
    app.answers[("GET", "/myself")] = (200, {"accountId": "a1", "emailAddress": "jane@acme.com"})
    app.answers[("GET", "/serverInfo")] = (200, {"baseUrl": "https://acme.atlassian.net"})
    got = JIRA.JiraAdapter(0)._identify("ca_1", "u")
    assert got == {"rest": "/", "user": "jane@acme.com", "site": "https://acme.atlassian.net"}
    assert [s["endpoint"] for s in app.seen] == ["/rest/api/3/myself", "/myself", "/serverInfo"]


def test_jira_search_posts_jql_and_links_issues(app):
    app.answers[("POST", "/rest/api/3/search/jql")] = (200, {"issues": [
        {"key": "SALES-7", "fields": {"summary": "Call Acme", "status": {"name": "To Do"}, "issuetype": {"name": "Task"},
                                      "assignee": {"displayName": "Jane"}, "labels": ["lead"], "project": {"key": "SALES"}}}],
        "nextPageToken": "tok2"})
    outcome, out, _ = _run(_adapter(JIRA, "JiraAdapter", site="https://acme.atlassian.net"), "jira.search",
                           {"jql": "project = SALES", "limit": 10})
    assert app.seen[0]["body"]["jql"] == "project = SALES" and app.seen[0]["body"]["maxResults"] == 10
    assert outcome.kind == "succeeded" and out["next_cursor"] == "tok2"
    assert out["issues"][0]["url"] == "https://acme.atlassian.net/browse/SALES-7" and out["issues"][0]["assignee"] == "Jane"


def test_jira_issue_is_created_with_a_document_description(app):
    app.answers[("POST", "/issue")] = (201, {"id": "10042", "key": "SALES-8"})
    outcome, out, _ = _run(_adapter(JIRA, "JiraAdapter", site="https://acme.atlassian.net", rest="/"), "jira.issue",
                           {"project": "sales", "summary": "Follow up Acme", "description": "Line one\nline two\n\nSecond", "labels": ["lead"]})
    fields = app.seen[0]["body"]["fields"]
    assert fields["project"] == {"key": "SALES"} and fields["issuetype"] == {"name": "Task"} and fields["labels"] == ["lead"]
    assert fields["description"]["content"][0]["content"] == [{"type": "text", "text": "Line one"}, {"type": "hardBreak"},
                                                              {"type": "text", "text": "line two"}]
    assert len(fields["description"]["content"]) == 2
    assert outcome.kind == "succeeded" and out["key"] == "SALES-8" and out["url"] == "https://acme.atlassian.net/browse/SALES-8"


def test_jira_errors_are_read(app):
    app.answers[("POST", "/rest/api/3/issue")] = (400, {"errorMessages": [], "errors": {"issuetype": "Specify a valid issue type"}})
    outcome, _, _ = _run(_adapter(JIRA, "JiraAdapter"), "jira.issue", {"project": "SALES", "summary": "x", "issue_type": "Lead"})
    assert outcome.kind == "provider_error" and "Specify a valid issue type" in outcome.detail



INSTANCE = "https://acme.my.salesforce.com"


def test_salesforce_identify_falls_back_to_login_and_keeps_the_instance(app):
    app.answers[("GET", "https://login.salesforce.com/services/oauth2/userinfo")] = (
        200, {"user_id": "005x", "email": "jane@acme.com", "organization_id": "00Dx",
              "urls": {"rest": f"{INSTANCE}/services/data/v{{version}}/"}})
    got = SF.SalesforceAdapter(0)._identify("ca_1", "u")
    assert got == {"user": "jane@acme.com", "instance_url": INSTANCE, "org_id": "00Dx"}
    assert SF.instance_of("https://evil.example.com/x") == "" and SF.instance_of("http://acme.my.salesforce.com") == ""


def test_salesforce_query_adds_a_limit_and_strips_attributes(app):
    url = f"{INSTANCE}/services/data/{SF.VERSION}/query"
    app.answers[("GET", url)] = (200, {"totalSize": 1, "done": True, "records": [
        {"attributes": {"type": "Lead", "url": "/x"}, "Id": "00Q1", "Email": "a@b.com", "Owner": {"attributes": {"type": "User"}, "Name": "Jane"}}]})
    outcome, out, _ = _run(_adapter(SF, "SalesforceAdapter", instance_url=INSTANCE), "salesforce.query",
                           {"soql": "SELECT Id, Email, Owner.Name FROM Lead"})
    assert _query(app.seen[0])["q"] == "SELECT Id, Email, Owner.Name FROM Lead LIMIT 200"
    assert outcome.kind == "succeeded"
    assert out["records"] == [{"type": "Lead", "Id": "00Q1", "Email": "a@b.com", "Owner": {"type": "User", "Name": "Jane"}}]


def test_salesforce_upsert_updates_known_emails_and_creates_the_rest(app):
    base = f"{INSTANCE}/services/data/{SF.VERSION}"
    app.answers[("GET", f"{base}/query")] = (200, {"records": [{"Id": "00Q1", "Email": "known@acme.com"}]})
    app.answers[("PATCH", f"{base}/composite/sobjects")] = (200, [{"id": "00Q1", "success": True, "errors": []}])
    app.answers[("POST", f"{base}/composite/sobjects")] = (200, [{"id": "00Q2", "success": True, "errors": []}])
    outcome, out, _ = _run(_adapter(SF, "SalesforceAdapter", instance_url=INSTANCE), "salesforce.upsert", {"records": [
        {"email": "Known@acme.com", "title": "CTO", "company": "", "profile_url": "https://linkedin.com/in/x"},
        {"email": "new@acme.com", "name": "Sam Lee", "domain": "acme.com"},
        {"email": "noname@acme.com"}]})
    assert "O'" not in _query(app.seen[0])["q"] and "IN ('known@acme.com', 'new@acme.com', 'noname@acme.com')" in _query(app.seen[0])["q"]
    update, create = app.seen[1], app.seen[2]
    assert update["method"] == "PATCH" and update["body"]["records"] == [
        {"attributes": {"type": "Lead"}, "id": "00Q1", "Title": "CTO", "Email": "known@acme.com"}]
    assert create["body"]["records"] == [{"attributes": {"type": "Lead"}, "Website": "acme.com", "FirstName": "Sam",
                                          "LastName": "Lee", "Email": "new@acme.com", "Company": "[not provided]"}]
    assert outcome.kind == "succeeded" and (out["created"], out["updated"]) == (1, 1)
    assert out["records"][0]["url"] == f"{INSTANCE}/lightning/r/Lead/00Q1/view"
    assert out["failed"] == [{"email": "noname@acme.com", "error": "Salesforce needs a last name to create a Lead: pass last_name or name."}]
    assert out["ignored_fields"] == ["profile_url"]


@pytest.mark.parametrize("payload", [
    {"soql": "DELETE FROM Lead"}, {"cursor": "/services/data/v62.0/sobjects/Lead"}])
def test_salesforce_query_refuses_anything_but_a_select(payload):
    with pytest.raises(Err):
        _adapter(SF, "SalesforceAdapter").validate_input("salesforce.query", payload)


@pytest.mark.parametrize("payload", [
    {"records": []}, {"records": [{"name": "No Email"}]}, {"object": "Account", "records": [{"email": "a@b.com"}]},
    {"records": [{"email": "a@b.com"}, {"email": "A@b.com"}]}, {"records": [{"email": "x'@b.com"}]},
    {"records": [{"email": "a@b.com", "fields": {"bad name": 1}}]}])
def test_salesforce_upsert_refuses_bad_rows(payload):
    with pytest.raises(Err):
        _adapter(SF, "SalesforceAdapter").validate_input("salesforce.upsert", payload)



def test_linkedinads_analytics_url_is_restli():
    url = LIA.analytics_url("123", "campaign", "date", "2026-11-04", "2026-12-03", "456")
    assert url == ("https://api.linkedin.com/rest/adAnalytics?q=analytics&pivot=CAMPAIGN&timeGranularity=DAILY"
                   "&dateRange=(start:(year:2026,month:11,day:4),end:(year:2026,month:12,day:3))"
                   "&accounts=List(urn%3Ali%3AsponsoredAccount%3A123)"
                   "&fields=pivotValues,dateRange,impressions,clicks,landingPageClicks,costInLocalCurrency,"
                   "externalWebsiteConversions,oneClickLeads,totalEngagements"
                   "&campaigns=List(urn%3Ali%3AsponsoredCampaign%3A456)")


def test_linkedinads_report_joins_names_and_sends_the_version(app):
    url = LIA.analytics_url("123", "campaign", "none", "2026-11-04", "2026-12-03", "")
    app.answers[("GET", url)] = (200, {"elements": [
        {"pivotValues": ["urn:li:sponsoredCampaign:456"], "impressions": 2000, "clicks": 40, "costInLocalCurrency": "120.50",
         "externalWebsiteConversions": 4, "oneClickLeads": 2},
        {"pivotValues": ["urn:li:sponsoredCampaign:789"], "impressions": 100, "clicks": 1, "costInLocalCurrency": "3.00"}]})
    app.answers[("GET", f"{LIA.API}/adAccounts/123/adCampaigns?q=search&pageSize=1000")] = (200, {"elements": [
        {"id": 456, "name": "CTO US", "status": "ACTIVE", "dailyBudget": {"amount": "50", "currencyCode": "USD"}}], "metadata": {}})
    outcome, out, _ = _run(_adapter(LIA, "LinkedInAdsAdapter"), "linkedinads.report", {"ad_account_id": "urn:li:sponsoredAccount:123"})
    headers = {p["name"]: p["value"] for p in app.seen[0]["parameters"] if p["type"] == "header"}
    assert headers == {"LinkedIn-Version": LIA.VERSION, "X-Restli-Protocol-Version": "2.0.0"}
    assert outcome.kind == "succeeded"
    top = out["rows"][0]
    assert top["campaign_id"] == "456" and top["campaign_name"] == "CTO US" and top["daily_budget"] == 50.0
    assert top["cost"] == 120.5 and top["cpc"] == 3.01 and top["cost_per_conversion"] == 30.12 and top["cost_per_lead"] == 60.25
    assert out["totals"]["cost"] == 123.5 and out["totals"]["leads"] == 2


def _campaign(status="ACTIVE"):
    return (200, {"id": 456, "name": "CTO US", "status": status, "dailyBudget": {"amount": "50", "currencyCode": "USD"}})


def test_linkedinads_campaign_dry_run_writes_nothing(app):
    app.answers[("GET", f"{LIA.API}/adAccounts/123/adCampaigns/456")] = _campaign()
    outcome, out, _ = _run(_adapter(LIA, "LinkedInAdsAdapter"), "linkedinads.campaign",
                           {"ad_account_id": "123", "campaign_id": "456", "daily_budget": 30, "dry_run": True})
    assert len(app.seen) == 1 and outcome.kind == "succeeded"
    assert out["would_change"] == ["daily_budget"] and out["changed"] == [] and out["after"]["daily_budget"] == 30.0


def test_linkedinads_campaign_pause_is_a_partial_update(app):
    app.answers[("GET", f"{LIA.API}/adAccounts/123/adCampaigns/456")] = _campaign()
    app.answers[("POST", f"{LIA.API}/adAccounts/123/adCampaigns/456")] = (204, {"raw": ""})
    outcome, out, _ = _run(_adapter(LIA, "LinkedInAdsAdapter"), "linkedinads.campaign",
                           {"ad_account_id": "123", "campaign_id": "456", "status": "paused", "daily_budget": 25.5})
    sent = app.seen[1]
    assert sent["body"] == {"patch": {"$set": {"status": "PAUSED", "dailyBudget": {"amount": "25.50", "currencyCode": "USD"}}}}
    assert {"name": "X-RestLi-Method", "value": "PARTIAL_UPDATE", "type": "header"} in sent["parameters"]
    assert outcome.kind == "succeeded" and out["changed"] == ["status", "daily_budget"] and out["before"]["status"] == "active"


def test_linkedinads_campaign_outside_active_or_paused_is_refused(app):
    app.answers[("GET", f"{LIA.API}/adAccounts/123/adCampaigns/456")] = _campaign("ARCHIVED")
    outcome, _, _ = _run(_adapter(LIA, "LinkedInAdsAdapter"), "linkedinads.campaign",
                         {"ad_account_id": "123", "campaign_id": "456", "status": "active"})
    assert outcome.kind == "provider_error" and "archived" in outcome.detail and len(app.seen) == 1


@pytest.mark.parametrize("capability,payload", [
    ("linkedinads.report", {"ad_account_id": "abc"}),
    ("linkedinads.report", {"ad_account_id": "123", "level": "geo"}),
    ("linkedinads.campaign", {"ad_account_id": "123", "campaign_id": "456"}),
    ("linkedinads.campaign", {"ad_account_id": "123", "campaign_id": "456", "status": "archived"}),
    ("linkedinads.campaign", {"ad_account_id": "123", "campaign_id": "456", "daily_budget": 0}),
    ("slack.message", {"channel": "C01SALES"}),
    ("slack.message", {"channel": "C01SALES", "text": "x", "thread_ts": "yesterday"}),
    ("teams.message", {"team": "Sales", "text": "x"}),
    ("jira.search", {}),
    ("jira.issue", {"project": "sales team", "summary": "x"}),
    ("jira.issue", {"project": "SALES", "summary": "x", "labels": ["two words"]}),
])
def test_bad_input_is_refused(capability, payload):
    mod = APPS[capability.split(".")[0]]
    cls = {SLACK: "SlackAdapter", TEAMS: "TeamsAdapter", JIRA: "JiraAdapter", LIA: "LinkedInAdsAdapter"}[mod]
    with pytest.raises(Err):
        _adapter(mod, cls).validate_input(capability, payload)


def test_a_workspace_without_a_connection_is_told_before_anything_runs():
    a = SLACK.SlackAdapter(0)
    a.context = {"organization_id": ORG, "resources": _Store()}
    with pytest.raises(Err) as e:
        a.validate_input("slack.message", {"channel": "C01SALES", "text": "hi"})
    assert "slack.account" in str(e.value.message if hasattr(e.value, "message") else e.value)



LIVE = {"jira", "salesforce", "slack", "teams"}


@pytest.mark.parametrize("slug", sorted(APPS))
def test_wired(slug):
    adapters = importlib.import_module("app.adapters")
    mod = APPS[slug]
    assert adapters.wired_capabilities(slug) == set(mod.ENDPOINTS) == set(PROVIDERS[slug]["capabilities"])
    if slug in LIVE:
        assert PROVIDERS[slug]["account"] == "active"
        for cap in mod.ENDPOINTS:
            assert is_listed(cap) and effective_status(cap) == "live"
        return
    assert PROVIDERS[slug]["account"] == "pending" and mod.VERIFIED == set()
    for cap in mod.ENDPOINTS:
        assert not is_listed(cap) and effective_status(cap) == "coming_soon"


def test_loops_draft_posts_always_draft_ad_changes_and_refuse_connecting():
    loops = importlib.import_module("app.loops")
    assert {"slack.message", "teams.message", "linkedinads.campaign"} <= loops.DRAFTED
    assert "linkedinads.campaign" in loops.ALWAYS_DRAFTED and "slack.message" not in loops.ALWAYS_DRAFTED
    assert {f"{ns}.account" for ns in APPS} <= loops.REFUSED
