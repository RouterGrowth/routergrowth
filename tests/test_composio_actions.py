import importlib
import json
from types import SimpleNamespace

ACCOUNT = "ca_slack0001"


class _Resp:
    def __init__(self, status_code=200, body=None):
        self.status_code, self._body = status_code, body
        self.content = b"x" if body is not None else b""
        self.text = json.dumps(body) if body is not None else ""

    def json(self):
        return self._body


TOOLS_PAGE_1 = {"items": [
    {"slug": "SLACK_SEARCH_MESSAGES", "name": "Search messages", "description": "Search the workspace's messages.",
     "version": "20251201_00", "tags": ["important"], "is_deprecated": False,
     "input_parameters": {"type": "object", "required": ["query"], "properties": {
         "query": {"type": "string", "description": "Search text", "examples": ["pricing"]},
         "count": {"type": "integer", "default": 20, "description": "Results per page"}}}},
    {"slug": "SLACK_SEND_MESSAGE", "name": "Send message", "description": "Post a message.", "version": "20251201_00",
     "tags": [], "is_deprecated": False,
     "input_parameters": {"type": "object", "required": ["channel"], "properties": {
         "channel": {"type": "string"}, "markdown_text": {"type": "string"}}}},
], "next_cursor": "page2", "total_pages": 2, "current_page": 1, "total_items": 4}
TOOLS_PAGE_2 = {"items": [
    {"slug": "SLACK_DELETE_A_MESSAGE", "name": "Delete a message", "description": "Delete one message.",
     "version": "20251201_00", "tags": [], "is_deprecated": False,
     "input_parameters": {"type": "object", "required": ["channel", "ts"], "properties": {
         "channel": {"type": "string"}, "ts": {"type": "string"}}}},
    {"slug": "SLACK_OLD_THING", "name": "Old", "description": "", "version": "1", "tags": [], "is_deprecated": True,
     "input_parameters": {}},
], "next_cursor": None, "total_pages": 2, "current_page": 2, "total_items": 4}


def _mods():
    return SimpleNamespace(actions=importlib.import_module("app.composio_actions"),
                           endpoints=importlib.import_module("app.endpoints"),
                           composio=importlib.import_module("app.adapters.composio"),
                           executor=importlib.import_module("app.executor"),
                           db=importlib.import_module("app.db"))


def _live(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("COMPOSIO_API_KEY", "test-composio-key")
    importlib.import_module("app.config").get_settings.cache_clear()


def _fake_composio(monkeypatch, m, pages=(TOOLS_PAGE_1, TOOLS_PAGE_2), execute=None, status="ACTIVE"):
    calls = []

    def send(method, url, **kw):
        calls.append((method, url, kw))
        if method == "GET" and url.endswith("/tools"):
            if pages is None:
                return _Resp(500, {"error": {"message": "down"}})
            return _Resp(200, pages[1] if (kw.get("params") or {}).get("cursor") == "page2" else pages[0])
        if method == "GET" and "/connected_accounts/" in url:
            return _Resp(200, {"id": ACCOUNT, "status": status})
        if method == "POST" and "/tools/execute/" in url:
            return execute(url, kw["json"]) if execute else _Resp(200, {"data": {"messages": {"total": 1}},
                                                                         "error": None, "successful": True})
        return _Resp(404, {"error": {"message": "unexpected " + url}})
    monkeypatch.setattr(m.composio, "send", send)
    return calls


def _sync(m, providers=("slack",)):
    db = m.db.SessionLocal()
    try:
        return m.actions.sync(db, list(providers))
    finally:
        db.close()


def _connect(m, org, status="OK"):
    db = m.db.SessionLocal()
    try:
        m.executor.ResourceStore(db, org, "slack").put("slack_account", "main", ACCOUNT, {"status": status})
        db.commit()
    finally:
        db.close()


def test_action_names_decide_reads_writes_and_deletes():
    actions = importlib.import_module("app.composio_actions")
    read = {"writes": False, "destructive": False}
    assert actions.classify("slack", "SLACK_LIST_ALL_CHANNELS") == read
    assert actions.classify("slack", "SLACK_FETCH_CONVERSATION_HISTORY") == read
    assert actions.classify("teams", "MICROSOFT_TEAMS_CHATS_GET_ALL_MESSAGES") == read
    assert actions.classify("hubspot", "HUBSPOT_LIST_BLOG_POSTS") == read
    assert actions.classify("slack", "SLACK_SEND_MESSAGE") == {"writes": True, "destructive": False}
    assert actions.classify("jira", "JIRA_GET_OR_CREATE_ISSUE")["writes"] is True
    assert actions.classify("slack", "SLACK_MARK_AS_READ")["writes"] is True
    assert actions.classify("jira", "JIRA_DELETE_ISSUE") == {"writes": True, "destructive": True}
    assert actions.classify("hubspot", "HUBSPOT_ARCHIVE_CONTACT")["destructive"] is True
    assert actions.classify("googleanalytics", "GOOGLE_ANALYTICS_RUN_REPORT")["writes"] is True
    assert actions.classify("hubspot", "HUBSPOT_MERGE_CONTACTS") == {"writes": True, "destructive": True}


def test_composios_own_read_only_mark_decides_when_it_gives_one():
    actions = importlib.import_module("app.composio_actions")
    read = {"writes": False, "destructive": False}
    assert actions.classify("slack", "SLACK_SET_SLACK_LIST_ACCESS", ["openWorldHint", "updateHint"])["writes"] is True
    assert actions.classify("salesforce", "SALESFORCE_ABORT_QUERY_JOB", ["updateHint", "destructiveHint"])["writes"] is True
    assert actions.classify("googleanalytics", "GOOGLE_ANALYTICS_RUN_REPORT", ["readOnlyHint", "idempotentHint"]) == read
    assert actions.classify("slack", "SLACK_WHO_AM_I", ["openWorldHint", "readOnlyHint"]) == read
    assert actions.classify("jira", "JIRA_CREATE_JQL_AUTOCOMPLETEDATA", ["readOnlyHint"])["writes"] is True


def test_sync_lists_every_published_action_and_hides_the_ones_dropped(client, monkeypatch):
    m = _mods()
    _live(monkeypatch)
    calls = _fake_composio(monkeypatch, m)
    assert _sync(m) == {"slack": {"upserted": 3, "hidden": 0}}
    listed = [(c[0], c[1].rsplit("/", 1)[-1], c[2].get("params")) for c in calls]
    assert listed == [("GET", "tools", {"toolkit_slug": "slack", "limit": 1000}),
                      ("GET", "tools", {"toolkit_slug": "slack", "limit": 1000, "cursor": "page2"})]
    assert calls[0][2]["headers"]["x-api-key"] == "test-composio-key"

    db = m.db.SessionLocal()
    try:
        row = m.endpoints.get_endpoint(db, "slack", "SLACK_SEARCH_MESSAGES")
        assert row.source == "composio" and row.method == "POST" and row.title == "Slack: Search messages"
        assert row.tags[:2] == ["composio", "read"] and "important" in row.tags
        assert row.input["body"]["required"] == ["query"]
        assert row.input["body"]["properties"]["query"] == {"type": "string", "description": "Search text", "example": "pricing"}
        assert row.cost["model"] == "free" and m.endpoints.hold_micro(row, {"query": "x"}, None) == 0
        assert row.meta["composio"] == {"toolkit": "slack", "version": "20251201_00", "rules": m.actions.RULES,
                                        "writes": False, "destructive": False}
        assert m.endpoints.get_endpoint(db, "slack", "SLACK_DELETE_A_MESSAGE").tags[:3] == ["composio", "write", "destructive"]
        assert m.endpoints.get_endpoint(db, "slack", "SLACK_OLD_THING") is None
    finally:
        db.close()

    _fake_composio(monkeypatch, m, pages=({**TOOLS_PAGE_1, "next_cursor": None}, TOOLS_PAGE_2))
    assert _sync(m) == {"slack": {"upserted": 2, "hidden": 1}}
    _fake_composio(monkeypatch, m, pages=None)
    assert _sync(m) == {"slack": {"error": "composio did not answer; rows kept"}}
    db = m.db.SessionLocal()
    try:
        assert m.endpoints.get_endpoint(db, "slack", "SLACK_DELETE_A_MESSAGE").status == "hidden"
        assert m.endpoints.get_endpoint(db, "slack", "SLACK_SEND_MESSAGE").status == "active"
    finally:
        db.close()
    importlib.import_module("app.config").get_settings.cache_clear()


def test_the_daily_sweep_syncs_active_apps_with_no_rows_then_waits_a_day(client, monkeypatch):
    m = _mods()
    _live(monkeypatch)
    _fake_composio(monkeypatch, m)
    monkeypatch.setattr(m.actions, "synced_providers", lambda: ["slack"])
    db = m.db.SessionLocal()
    try:
        assert m.actions.due(db) == ["slack"]
        assert m.actions.sweep(db) == {"slack": {"upserted": 3, "hidden": 0}}
        assert m.actions.due(db) == [] and m.actions.sweep(db) is None
        for row in db.query(m.endpoints.ProviderEndpoint).filter_by(provider="slack", source="composio").all():
            row.meta = {"composio": {**row.meta["composio"], "rules": m.actions.RULES - 1}}
        db.commit()
        assert m.actions.due(db) == ["slack"]
        assert m.actions.sweep(db) == {"slack": {"upserted": 3, "hidden": 0}}
        assert m.actions.due(db) == []
    finally:
        db.close()
    monkeypatch.setenv("COMPOSIO_API_KEY", "")
    importlib.import_module("app.config").get_settings.cache_clear()
    db = m.db.SessionLocal()
    try:
        assert m.actions.sweep(db) is None
    finally:
        db.close()


def test_an_action_runs_on_the_workspaces_own_connection_for_free(signed_up, monkeypatch):
    m = _mods()
    c, h, org = signed_up["client"], signed_up["headers"], signed_up["org"]
    _live(monkeypatch)
    calls = _fake_composio(monkeypatch, m)
    _sync(m)
    assert c.get("/v1/catalog/providers/slack").json()["endpoints"]["status"] == "live"

    r = c.post("/v1/run", json={"provider": "slack", "endpoint": "SLACK_SEARCH_MESSAGES", "input": {"query": "pricing"}},
               headers=h)
    assert r.status_code == 400 and "slack.account" in r.text
    assert not [x for x in calls if "/tools/execute/" in x[1]]

    _connect(m, org)
    before = c.get("/v1/wallet", headers=h).json()
    r = c.post("/v1/run", json={"provider": "slack", "endpoint": "SLACK_SEARCH_MESSAGES",
                                "input": {"query": "pricing", "account_id": "main"}}, headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "succeeded" and d["result"]["data"] == {"messages": {"total": 1}}
    assert d["result"]["account"] == "main" and d["billing"]["charged"] == "0"
    method, url, kw = [x for x in calls if "/tools/execute/" in x[1]][-1]
    assert method == "POST" and url.endswith("/tools/execute/SLACK_SEARCH_MESSAGES")
    assert kw["json"] == {"connected_account_id": ACCOUNT, "user_id": f"{org}:slack:main",
                          "arguments": {"query": "pricing"}, "version": "20251201_00"}
    after = c.get("/v1/wallet", headers=h).json()
    assert after["balance"] == before["balance"] and after["reserved"] == "0"

    r = c.post("/v1/run", json={"provider": "slack", "endpoint": "SLACK_SEARCH_MESSAGES", "input": {}}, headers=h)
    assert r.status_code == 400 and "query" in r.text and "pricing" in r.text

    _fake_composio(monkeypatch, m, execute=lambda url, body: _Resp(200, {"data": {}, "successful": False,
                                                                          "error": "channel_not_found"}))
    r = c.post("/v1/run", json={"provider": "slack", "endpoint": "SLACK_SEND_MESSAGE",
                                "input": {"channel": "C0NOPE", "markdown_text": "hi"}}, headers=h)
    d = r.json()
    assert d["status"] == "failed" and "channel_not_found" in d["error"]["message"] and d["billing"]["charged"] == "0"

    inspect = c.post("/v1/inspect", json={"provider": "slack", "endpoint": "SLACK_DELETE_A_MESSAGE"}, headers=h).json()
    assert inspect["effect"] == "destructive" and inspect["billing"]["hold"] == "0"
    assert any("Composio action on Slack" in x for x in inspect["hints"])
    assert any("cannot be undone" in x for x in inspect["hints"])
    assert any("slack.message" in x for x in inspect["hints"])
    assert c.post("/v1/inspect", json={"provider": "slack", "endpoint": "SLACK_SEARCH_MESSAGES"},
                  headers=h).json()["effect"] == "read"
    found = c.post("/v1/discover", json={"query": "search slack messages", "kind": "endpoint"}, headers=h).json()
    assert any(i.get("endpoint") == "SLACK_SEARCH_MESSAGES" for i in found["items"])
    importlib.import_module("app.config").get_settings.cache_clear()


def test_a_connection_waiting_for_approval_is_read_again_then_refused(signed_up, monkeypatch):
    m = _mods()
    c, h, org = signed_up["client"], signed_up["headers"], signed_up["org"]
    _live(monkeypatch)
    calls = _fake_composio(monkeypatch, m, status="INITIATED")
    _sync(m)
    _connect(m, org, status="PENDING")
    r = c.post("/v1/run", json={"provider": "slack", "endpoint": "SLACK_SEARCH_MESSAGES", "input": {"query": "x"}},
               headers=h)
    d = r.json()
    assert d["status"] == "failed" and "slack.account" in d["error"]["message"]
    assert any("/connected_accounts/" in x[1] for x in calls) and not any("/tools/execute/" in x[1] for x in calls)
    importlib.import_module("app.config").get_settings.cache_clear()


def test_a_loop_reads_through_actions_but_never_writes(client, monkeypatch):
    m = _mods()
    loops = importlib.import_module("app.loops")
    _live(monkeypatch)
    _fake_composio(monkeypatch, m)
    _sync(m)
    db = m.db.SessionLocal()
    try:
        agent = SimpleNamespace(db=db, auto=False, cap=1_000_000, left=lambda: 1_000_000,
                                _refuse=lambda code, message: (code, message))
        refused = loops.Agent._gate(agent, "run", {"provider": "slack", "endpoint": "SLACK_SEND_MESSAGE", "input": {}})
        assert refused[0] == "not_available_in_a_loop" and "changes something in Slack" in refused[1]
        assert loops.Agent._gate(agent, "run", {"provider": "slack", "endpoint": "SLACK_DELETE_A_MESSAGE"})[0] \
            == "not_available_in_a_loop"
        assert loops.Agent._gate(agent, "run", {"provider": "slack", "endpoint": "SLACK_SEARCH_MESSAGES",
                                                "input": {"query": "x"}, "max_cost": "0.10"}) is None
    finally:
        db.close()
    importlib.import_module("app.config").get_settings.cache_clear()
