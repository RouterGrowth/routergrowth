"""Jira adapter (2026-12-03): the customer's own Jira Cloud site, connected through Composio
(toolkit `jira`, Composio-managed Atlassian sign-in; the person names their site, the part
before .atlassian.net, on the connect page). Composio keeps and refreshes the token and forwards
RouterGrowth's request to the Jira REST API v3 (app/adapters/composio.py, lifecycle in
app/adapters/connected.py, dispatch in app/adapters/connected_app.py).

  jira.accounts  → every Jira connection the workspace holds. Free.
  jira.account   → a Connect Link for a named connection, its status, or its removal.
  jira.projects  → GET /rest/api/3/project/search (with issue types): the projects the
                   connected person can see, and the issue types each one takes.
  jira.search    → POST /rest/api/3/search/jql: issues for a JQL query, newest first by default,
                   paged with nextPageToken.
  jira.issue     → POST /rest/api/3/issue: one new issue in a project (summary, description,
                   type, labels, priority), with its key and link."""

import re

from ..errors import err
from ..pricing import price
from . import composio
from .base import Outcome
from .connected_app import ConnectedApp, data, items, limit, text

KIND = "jira_account"
TOOLKIT = "jira"
REST = "/rest/api/3"
CALL_USD = 0.0
DEFAULT_ISSUES = 25
MAX_ISSUES = 100
DEFAULT_PROJECTS = 50
MAX_PROJECTS = 100
MAX_DESCRIPTION = 30_000

ENDPOINTS: dict[str, list[str]] = {
    "jira.accounts": ["/connected_accounts/{id}"],
    "jira.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "jira.projects": ["/tools/execute/proxy"],
    "jira.search": ["/tools/execute/proxy"],
    "jira.issue": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"jira.search": DEFAULT_ISSUES, "jira.projects": DEFAULT_PROJECTS}

FIELDS = ["summary", "status", "issuetype", "priority", "assignee", "reporter", "labels", "created", "updated", "project", "duedate"]
PROJECT_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,19}$")
LABEL = re.compile(r"^\S{1,255}$")
SITE = re.compile(r"^https://[a-z0-9][a-z0-9-]*\.(atlassian\.net|jira\.com)$")


def adf(plain: str) -> dict:
    """Plain text as an Atlassian Document: one paragraph per blank-line block, line breaks kept."""
    content = []
    for block in re.split(r"\n\s*\n", plain.strip()):
        lines = block.split("\n")
        para: list[dict] = []
        for i, line in enumerate(lines):
            if i:
                para.append({"type": "hardBreak"})
            if line:
                para.append({"type": "text", "text": line})
        if para:
            content.append({"type": "paragraph", "content": para})
    return {"type": "doc", "version": 1, "content": content}


def _name(person) -> str:
    return str((person or {}).get("displayName") or "") if isinstance(person, dict) else ""


class JiraAdapter(ConnectedApp):
    provider_slug = "jira"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "jira"
    APP, USE, WHAT = "Jira", "jira.projects", "that project or issue"
    HOLDER = "a user of the Jira site, who names the site (the part before .atlassian.net) on that page"
    IDENTITY = ("site", "user")
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    def detail(self, body: dict) -> str:
        inner = data(body)
        said = [str(m) for m in inner.get("errorMessages") or [] if m]
        errors = inner.get("errors")
        if isinstance(errors, dict):
            said += [f"{k}: {v}" for k, v in errors.items()]
        return "; ".join(said)[:500] or super().detail(body)

    def _identify(self, connected_account_id: str, user: str) -> dict:
        for prefix in (REST, ""):
            code, body = composio.proxy(connected_account_id, user, "GET", f"{prefix}/myself")
            if code == 200 and data(body).get("accountId"):
                break
        else:
            return {}
        me, out = data(body), {"rest": prefix or "/"}
        who = str(me.get("emailAddress") or me.get("displayName") or "").strip()
        if who:
            out["user"] = who[:200]
        code, body = composio.proxy(connected_account_id, user, "GET", f"{prefix}/serverInfo")
        site = str(data(body).get("baseUrl") or "").rstrip("/").lower() if code == 200 else ""
        if SITE.match(site):
            out["site"] = site
        return out

    def _site(self, row: dict) -> str:
        site = str((row.get("meta") or {}).get("site") or "")
        return site if SITE.match(site) else ""

    def _rest(self, row: dict) -> str:
        """The API path under the connection's base: /rest/api/3, or "" when the base already ends in it."""
        found = str((row.get("meta") or {}).get("rest") or REST)
        return "" if found == "/" else found

    def validate_data(self, capability: str, payload: dict) -> dict:
        if capability == "jira.projects":
            return {"query": text(payload, "query", 100), "limit": limit(payload, DEFAULT_PROJECTS, MAX_PROJECTS)}
        if capability == "jira.search":
            return {"jql": text(payload, "jql", 5000, required=True), "limit": limit(payload, DEFAULT_ISSUES, MAX_ISSUES),
                    "cursor": text(payload, "cursor", 2000)}
        project = text(payload, "project", 20, required=True).upper()
        if not PROJECT_KEY.match(project):
            raise err("invalid_request", "project must be a project key such as SALES (see jira.projects).")
        labels = payload.get("labels") or []
        if not isinstance(labels, list) or not all(isinstance(x, str) and LABEL.match(x) for x in labels) or len(labels) > 20:
            raise err("invalid_request", "labels must be a list of up to 20 words without spaces.")
        return {"project": project, "summary": text(payload, "summary", 255, required=True).replace("\n", " "),
                "description": text(payload, "description", MAX_DESCRIPTION),
                "issue_type": text(payload, "issue_type", 60) or "Task", "labels": labels,
                "priority": text(payload, "priority", 60)}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        if capability == "jira.projects":
            query = {"maxResults": payload["limit"], "expand": "issueTypes,description", **({"query": payload["query"]} if payload["query"] else {})}
            code, body = self.call(row, "GET", f"{self._rest(row)}/project/search", query=query)
            return code, {**body, "_site": self._site(row)}
        if capability == "jira.search":
            request = {"jql": payload["jql"], "maxResults": payload["limit"], "fields": FIELDS}
            if payload["cursor"]:
                request["nextPageToken"] = payload["cursor"]
            code, body = self.call(row, "POST", f"{self._rest(row)}/search/jql", body=request)
            return code, {**body, "_site": self._site(row)}
        fields = {"project": {"key": payload["project"]}, "summary": payload["summary"],
                  "issuetype": {"name": payload["issue_type"]}}
        if payload["description"]:
            fields["description"] = adf(payload["description"])
        if payload["labels"]:
            fields["labels"] = payload["labels"]
        if payload["priority"]:
            fields["priority"] = {"name": payload["priority"]}
        code, body = self.call(row, "POST", f"{self._rest(row)}/issue", body={"fields": fields})
        if code == 201:
            code = 200
        return code, {**body, "_site": self._site(row), "_asked": {k: payload[k] for k in ("project", "summary", "issue_type")}}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        inner = data(body)
        if capability == "jira.projects" and not items(inner.get("values")):
            return Outcome("no_match", billable=False, detail="no project the connected account can see matched")
        if capability == "jira.search" and not items(inner.get("issues")):
            return Outcome("no_match", billable=False, detail="no issue matched the JQL")
        if capability == "jira.issue" and not inner.get("key"):
            return Outcome("provider_error", billable=False, detail="Jira answered without the new issue's key")
        return Outcome("succeeded", billable=True)

    def normalize_data(self, capability: str, b: dict) -> dict:
        inner, site, account = data(b), b.get("_site") or "", b.get("_name") or ""
        if capability == "jira.projects":
            rows = [{"key": p.get("key") or "", "name": p.get("name") or "", "type": p.get("projectTypeKey") or "",
                     "issue_types": [t.get("name") for t in items(p.get("issueTypes")) if not t.get("subtask")],
                     "url": f"{site}/browse/{p.get('key')}" if site and p.get("key") else ""}
                    for p in items(inner.get("values"))]
            return {"account": account, "site": site, "projects": rows, "count": len(rows),
                    "total": inner.get("total", len(rows)), "more": not inner.get("isLast", True)}
        if capability == "jira.search":
            rows = []
            for issue in items(inner.get("issues")):
                f = issue.get("fields") or {}
                key = issue.get("key") or ""
                rows.append({"key": key, "summary": f.get("summary") or "", "status": (f.get("status") or {}).get("name") or "",
                             "type": (f.get("issuetype") or {}).get("name") or "", "priority": (f.get("priority") or {}).get("name") or "",
                             "assignee": _name(f.get("assignee")), "reporter": _name(f.get("reporter")),
                             "labels": f.get("labels") or [], "project": (f.get("project") or {}).get("key") or "",
                             "created": f.get("created") or "", "updated": f.get("updated") or "", "due": f.get("duedate") or "",
                             "url": f"{site}/browse/{key}" if site and key else ""})
            return {"account": account, "site": site, "issues": rows, "count": len(rows),
                    "next_cursor": inner.get("nextPageToken") or ""}
        key = inner.get("key") or ""
        return {"account": account, "site": site, "key": key, "id": inner.get("id") or "",
                **(b.get("_asked") or {}), "url": f"{site}/browse/{key}" if site and key else ""}
