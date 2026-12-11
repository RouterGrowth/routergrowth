"""Composio actions as raw endpoints (2026-12-03): the long tail of every
app a workspace connects through Composio."""

import importlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func, text

from .catalog import PROVIDERS, account_active
from .errors import err
from .models import ProviderEndpoint

log = logging.getLogger("routergrowth.composio_actions")

APPS: dict[str, str] = {
    "googleads": "GoogleAdsAdapter",
    "googleanalytics": "GoogleAnalyticsAdapter",
    "hubspot": "HubSpotAdapter",
    "jira": "JiraAdapter",
    "linkedinads": "LinkedInAdsAdapter",
    "salesforce": "SalesforceAdapter",
    "searchconsole": "SearchConsoleAdapter",
    "slack": "SlackAdapter",
    "teams": "TeamsAdapter",
}
SOURCE = "composio"
SYNC_EVERY = timedelta(hours=24)
SWEEP_EVERY_S = 60 * 60
PAGE = 1000
MAX_PAGES = 10
MAX_DESCRIPTION = 600
MAX_FIELD_DESCRIPTION = 300
_SLUG = re.compile(r"^[A-Z0-9][A-Z0-9_]{1,127}$")
RULES = 2
HINTS = frozenset({"readOnlyHint", "destructiveHint", "updateHint", "createHint", "idempotentHint",
                   "openWorldHint"})

READ_VERBS = frozenset({
    "GET", "GETS", "LIST", "LISTS", "SEARCH", "SEARCHES", "FETCH", "FETCHES", "FIND", "FINDS", "RETRIEVE",
    "RETRIEVES", "QUERY", "READ", "READS", "LOOKUP", "DESCRIBE", "COUNT", "CHECK", "VIEW", "SHOW", "LOOK",
})
WRITE_WORDS = frozenset({
    "ABORT", "ACTIVATE", "ADD", "APPEND", "APPROVE", "ARCHIVE", "ASSIGN", "BLOCK", "CANCEL", "CHANGE", "CLEAR", "CLONE",
    "CONVERT", "CREATE", "DEACTIVATE", "DELETE", "DESTROY", "DISABLE", "DUPLICATE", "EDIT", "ENABLE", "ERASE",
    "EXECUTE", "FOLLOW", "FORWARD", "GRANT", "IMPORT", "INSERT", "INSTALL", "INVITE", "JOIN", "KICK", "LEAVE",
    "MARK", "MERGE", "MODIFY", "MOVE", "MUTE", "PATCH", "PUBLISH", "PURGE", "PUT", "REJECT", "REMOVE", "RENAME",
    "REPLACE", "REPLY", "RESET", "RESTORE", "REVOKE", "SCHEDULE", "SEND", "SUBMIT", "SUBSCRIBE", "TRANSITION",
    "TRASH", "TRIGGER", "UNARCHIVE", "UNBLOCK", "UNFOLLOW", "UNINSTALL", "UNLINK", "UNMUTE", "UNPIN",
    "UNENROLL", "UNSUBSCRIBE", "UPDATE", "UPLOAD", "UPSERT", "WIPE", "WRITE",
})
DESTRUCTIVE_WORDS = frozenset({
    "ARCHIVE", "CLEAR", "DEACTIVATE", "DELETE", "DELETES", "DESTROY", "ERASE", "KICK", "MERGE", "PURGE",
    "REMOVE", "REMOVES", "REVOKE", "TRASH", "UNINSTALL", "WIPE",
})


def is_app(provider: str) -> bool:
    return provider in APPS


def app_name(provider: str) -> str:
    return str((PROVIDERS.get(provider) or {}).get("name") or provider)


def _module(provider: str):
    return importlib.import_module(f"app.adapters.{provider}")


def toolkit(provider: str) -> str:
    return str(_module(provider).TOOLKIT)


def app_adapter(provider: str, organization_id: str, resources):
    """The app's own adapter, scoped to the workspace: it owns the connections."""
    adapter = getattr(_module(provider), APPS[provider])(0)
    adapter.context = {"organization_id": organization_id, "resources": resources}
    return adapter


def kind(provider: str) -> str:
    return str(_module(provider).KIND)


def own_capabilities(provider: str) -> list[str]:
    caps = list((PROVIDERS.get(provider) or {}).get("capabilities") or [])
    return [c for c in caps if not c.endswith((".accounts", ".account"))]


def words(provider: str, slug: str) -> list[str]:
    """The action's name as words, without the toolkit prefix (SLACK_, MICROSOFT_TEAMS_)."""
    s = slug.upper()
    for prefix in (toolkit(provider).upper() + "_", provider.upper() + "_"):
        if s.startswith(prefix):
            s = s[len(prefix):]
            break
    return [w for w in s.split("_") if w]


def classify(provider: str, slug: str, tags=()) -> dict:
    """{"writes", "destructive"} of one action. When Composio annotates it, the
    action reads only when Composio marks it read-only (SLACK_SET_SLACK_LIST_ACCESS
    has LIST in its name and changes who sees a list). Without annotations it
    reads when a read verb is in its name. Either way a write verb in the name
    makes it a write: a loop would rather skip a read than act alone."""
    ws = words(provider, slug)
    hints = {t for t in tags or () if t in HINTS}
    destructive = any(w in DESTRUCTIVE_WORDS for w in ws)
    marked = "readOnlyHint" in hints if hints else any(w in READ_VERBS for w in ws)
    reads = marked and not any(w in WRITE_WORDS for w in ws)
    return {"writes": not reads, "destructive": destructive}


def is_action(row) -> bool:
    return row is not None and getattr(row, "source", None) == SOURCE and is_app(row.provider)


def writes(row) -> bool:
    return bool(((row.meta or {}).get("composio") or {}).get("writes", True))


def destructive(row) -> bool:
    return bool(((row.meta or {}).get("composio") or {}).get("destructive", False))


def _field(prop: dict) -> dict:
    out = {}
    t = prop.get("type")
    if t is None and isinstance(prop.get("anyOf"), list):
        types = [x.get("type") for x in prop["anyOf"] if isinstance(x, dict) and x.get("type") not in (None, "null")]
        t = types[0] if len(types) == 1 else types or None
    if t is not None:
        out["type"] = t
    desc = str(prop.get("description") or prop.get("title") or "").strip()
    if desc:
        out["description"] = desc[:MAX_FIELD_DESCRIPTION]
    for key in ("default", "enum", "items", "format"):
        if key in prop and prop[key] not in (None, "", [], {}):
            out[key] = prop[key]
    examples = prop.get("examples")
    if isinstance(examples, list) and examples:
        out["example"] = examples[0]
    return out


def input_spec(params) -> dict:
    """Composio's input_parameters (a JSON schema) in the registry's spec shape."""
    params = params if isinstance(params, dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = [r for r in (params.get("required") or []) if isinstance(r, str) and r in props]
    fields = {name: _field(p) for name, p in props.items() if isinstance(p, dict)}
    return {"pathParams": {}, "queryParams": {}, "bodyType": "json",
            "body": {"type": "object", "properties": fields, "required": required}}


def fetch_tools(tk: str) -> list[dict] | None:
    """Every action Composio publishes for one toolkit, or None when it did not answer."""
    from .adapters import composio
    items, cursor = [], None
    for _ in range(MAX_PAGES):
        params = {"toolkit_slug": tk, "limit": PAGE}
        if cursor:
            params["cursor"] = cursor
        try:
            code, body = composio.call("GET", "/tools", params=params)
        except httpx.HTTPError as e:
            log.warning("composio tools list failed for %s: %s", tk, e.__class__.__name__)
            return None
        if code >= 400:
            log.warning("composio tools list for %s answered %s: %s", tk, code, composio.detail(body))
            return None
        items += [t for t in (body.get("items") or []) if isinstance(t, dict)]
        cursor = body.get("next_cursor")
        if not cursor:
            return items
    return items


def synced_providers() -> list[str]:
    return [p for p in sorted(APPS) if account_active(p)]


def _row_fields(provider: str, tool: dict) -> dict:
    slug = str(tool["slug"])
    own = [str(t) for t in (tool.get("tags") or []) if isinstance(t, str)]
    marks = classify(provider, slug, own)
    app = app_name(provider)
    name = str(tool.get("name") or slug).strip()
    description = re.sub(r"\s+", " ", str(tool.get("description") or tool.get("human_description") or "")).strip()
    tags = ["composio", "write" if marks["writes"] else "read"] + (["destructive"] if marks["destructive"] else [])
    tags += own[:8]
    return {
        "method": "POST",
        "title": f"{app}: {name}"[:200],
        "description": description[:MAX_DESCRIPTION],
        "tags": tags,
        "input": input_spec(tool.get("input_parameters")),
        "example": None,
        "cost": {"model": "free", "estimate_micro": 0,
                 "note": f"Free: an action on your own {app} connection costs nothing here.",
                 "source": "provider_rate_card"},
        "meta": {"composio": {"toolkit": toolkit(provider), "version": str(tool.get("version") or ""),
                              "rules": RULES, **marks}},
        "source": SOURCE,
        "status": "active",
    }


def sync(db, providers: list[str] | None = None) -> dict:
    """Upsert one row per published action; hide the ones Composio no longer
    lists. A toolkit Composio did not answer for keeps its rows as they are."""
    from .endpoints import upsert
    out = {}
    for provider in providers or synced_providers():
        tools = fetch_tools(toolkit(provider))
        if tools is None:
            out[provider] = {"error": "composio did not answer; rows kept"}
            continue
        seen = set()
        for tool in tools:
            slug = str(tool.get("slug") or "")
            if not _SLUG.match(slug) or tool.get("is_deprecated") is True:
                continue
            upsert(db, provider, slug, **_row_fields(provider, tool))
            seen.add(slug)
        hidden = 0
        for row in db.query(ProviderEndpoint).filter(ProviderEndpoint.provider == provider,
                                                     ProviderEndpoint.source == SOURCE,
                                                     ProviderEndpoint.status == "active").all():
            if row.endpoint not in seen:
                row.status = "hidden"
                hidden += 1
        out[provider] = {"upserted": len(seen), "hidden": hidden}
    db.commit()
    return out


def _old_rules(db, provider: str) -> bool:
    """True when the app's actions were labeled under older rules. A sync labels
    them all at once, so one row tells."""
    row = (db.query(ProviderEndpoint.meta).filter(ProviderEndpoint.provider == provider,
                                                  ProviderEndpoint.source == SOURCE,
                                                  ProviderEndpoint.status == "active").first())
    return row is not None and ((row[0] or {}).get("composio") or {}).get("rules") != RULES


def due(db) -> list[str]:
    """The active apps whose actions are missing, a day old or labeled under older rules."""
    latest = dict(db.query(ProviderEndpoint.provider, func.max(ProviderEndpoint.synced_at))
                  .filter(ProviderEndpoint.source == SOURCE).group_by(ProviderEndpoint.provider).all())
    cutoff = datetime.now(timezone.utc) - SYNC_EVERY
    out = []
    for provider in synced_providers():
        at = latest.get(provider)
        if at is not None and at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at is None or at < cutoff or _old_rules(db, provider):
            out.append(provider)
    return out


def sweep(db) -> dict | None:
    """Sync the apps that are due. Every worker of every machine runs this:
    on Postgres a transaction lock lets one of them do it at a time."""
    from .adapters import composio
    if not composio.configured():
        return None
    if db.get_bind().dialect.name == "postgresql":
        if not db.execute(text("SELECT pg_try_advisory_xact_lock(hashtext('composio_actions_sync'))")).scalar():
            db.rollback()
            return None
    providers = due(db)
    if not providers:
        db.rollback()
        return None
    return sync(db, providers)


def hints(row) -> list[str]:
    provider, app = row.provider, app_name(row.provider)
    out = [f"A Composio action on {app}: it runs on this workspace's own {app} connection, as the person who approved "
           f"it, and is free. Connect one with {provider}.account; when the workspace holds more than one, pass "
           f"account_id (the connection name from {provider}.accounts) in the input, or in query when the action has "
           "its own account_id field. The answer is Composio's data for the action, under data."]
    caps = own_capabilities(provider)
    if caps:
        out.append(f"RouterGrowth's own {', '.join(caps)} cover the common {app} jobs with clean fields"
                   + (" and keep posts as drafts in review mode" if any(c.endswith(".message") for c in caps) else "")
                   + ": prefer them when they fit, and use an action for anything else.")
    if destructive(row):
        out.append(f"This action deletes, removes or merges something in {app}, which cannot be undone from here: run it only "
                   "when the user asked for exactly that.")
    elif writes(row):
        out.append(f"This action changes something in {app}: confirm it with the user first. A loop never runs it by itself.")
    return out


class ActionAdapter:
    """The raw adapter for a Composio action row, scoped to one workspace."""

    def __init__(self, row: ProviderEndpoint, hold_micro: int, organization_id: str, resources):
        self.row, self.hold_micro = row, hold_micro
        self.provider_slug = row.provider
        self.app = app_adapter(row.provider, organization_id, resources)
        self.name = ""

    def _props(self) -> dict:
        spec = self.row.input if isinstance(self.row.input, dict) else {}
        body = spec.get("body") if isinstance(spec.get("body"), dict) else {}
        return body.get("properties") if isinstance(body.get("properties"), dict) else {}

    def validate_input(self, payload: dict) -> dict:
        from .endpoints import example_input, field_lines
        body, query = payload.get("body"), payload.get("query") or {}
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise err("invalid_request", f"input must be a JSON object: the arguments of {self.row.endpoint}.")
        if not isinstance(query, dict):
            raise err("invalid_request", "'query' must be an object.")
        args, props = dict(body), self._props()
        account = query.get("account_id")
        if account is None and "account_id" not in props:
            account = args.pop("account_id", None)
        required = ((self.row.input or {}).get("body") or {}).get("required") or []
        missing = [k for k in required if k not in args]
        if missing:
            lines = field_lines(self.row, missing)
            example = example_input(self.row)
            raise err("invalid_request",
                      f"Missing required input field(s): {', '.join(missing)}. "
                      + (" ".join(f"{ln}." for ln in lines) + " " if lines else "")
                      + (f"Example input: {json.dumps(example)}" if example else ""),
                      {"required": required, "fields": lines, "example": example})
        row = self.app._resolve(account)
        return {"body": args, "query": {}, "path": {}, "_account": str(row["external_id"]), "_name": row["name"]}

    def quote(self, payload: dict):
        from .adapters.base import Quote
        return Quote(price_micro=0)

    def _active(self, payload: dict) -> tuple[dict | None, str]:
        name = payload["_name"]
        row = self.app._resources().get(kind(self.row.provider), name)
        if not row or str(row["external_id"]) != payload["_account"]:
            return None, f"The {app_name(self.row.provider)} connection \"{name}\" is gone: run {self.row.provider}.accounts."
        if (row.get("meta") or {}).get("status") != "OK":
            row = self.app._refresh(row)
        status = (row.get("meta") or {}).get("status") or "PENDING"
        if status != "OK":
            return None, (f"The {app_name(self.row.provider)} connection \"{name}\" is {status.lower()}: run "
                          f"{self.row.provider}.account with name \"{name}\" for a link to approve it again.")
        return row, ""

    def execute(self, payload: dict, credential=None):
        from .adapters import composio
        from .adapters.base import RawProviderResponse
        started = time.monotonic()
        self.name = payload["_name"]

        def done(code: int, body: dict) -> RawProviderResponse:
            return RawProviderResponse(status_code=code, payload=body, duration_ms=int((time.monotonic() - started) * 1000))

        row, why = self._active(payload)
        if row is None:
            return done(409, {"error": why})
        request = {"connected_account_id": str(row["external_id"]),
                   "user_id": self.app._user(row["name"], row.get("meta")), "arguments": payload.get("body") or {}}
        version = ((self.row.meta or {}).get("composio") or {}).get("version")
        if version:
            request["version"] = version
        try:
            code, body = composio.call("POST", f"/tools/execute/{self.row.endpoint}", json=request)
        except httpx.TimeoutException:
            return done(408, {"error": f"{self.row.endpoint} timed out"})
        except httpx.HTTPError as e:
            return done(502, {"error": f"composio unreachable: {e.__class__.__name__}"})
        return done(code, body if isinstance(body, dict) else {"raw": body})

    def classify(self, response):
        from .adapters import composio
        from .adapters.base import Outcome
        p = response.payload if isinstance(response.payload, dict) else {}
        app = app_name(self.row.provider)
        if response.status_code == 408:
            return Outcome("provider_timeout", billable=False, detail=f"{app} did not answer in time")
        if response.status_code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="composio rate limit")
        if response.status_code == 409:
            return Outcome("provider_error", billable=False, detail=str(p.get("error") or "")[:400])
        if response.status_code >= 400:
            detail = composio.detail(p) or str(p.get("error") or "")
            return Outcome("provider_error", billable=False, detail=(detail or f"composio HTTP {response.status_code}")[:400])
        if p.get("successful") is False:
            return Outcome("provider_error", billable=False,
                           detail=(f"{app}: " + str(p.get("error") or "the action failed"))[:400])
        return Outcome("succeeded", billable=True)

    def cost(self, payload: dict, response) -> tuple[int, str]:
        return 0, "measured"

    def normalize(self, response) -> dict:
        p = response.payload if isinstance(response.payload, dict) else {}
        return {"provider": self.row.provider, "endpoint": self.row.endpoint, "http_status": response.status_code,
                "raw": True, "account": self.name, "data": p.get("data")}
