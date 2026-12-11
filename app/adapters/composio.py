"""Composio client (2026-11-27): the connection layer behind customer-owned
app accounts that sign in with OAuth (HubSpot first)."""

import httpx

from ..config import get_settings
from .base import parse_json, path_id

TIMEOUT_S = 45


def send(method: str, url: str, **kw) -> httpx.Response:
    """All HTTP goes through here so tests can replace it."""
    return httpx.request(method, url, timeout=TIMEOUT_S, **kw)


def configured() -> bool:
    return bool(get_settings().composio_api_key)


def user_id(organization_id: str, toolkit: str, label: str) -> str:
    """The Composio user one connection lives under: the workspace, the app
    and the connection's label, so the tenant boundary is in the id itself."""
    return f"{organization_id}:{toolkit}:{label}"


def call(method: str, path: str, **kw) -> tuple[int, dict]:
    s = get_settings()
    r = send(method, s.composio_base_url.rstrip("/") + path,
             headers={"x-api-key": s.composio_api_key, "Accept": "application/json"}, **kw)
    return r.status_code, parse_json(r)


def detail(body: dict) -> str:
    """Composio's own error, as one line: {"error": {"message", "slug", "suggested_fix"}}."""
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    message = str(error.get("message") or body.get("message") or body.get("raw") or "").strip()
    slug = str(error.get("slug") or "").strip()
    return (f"{message} ({slug})" if message and slug else message or slug)[:400]


def connect_link(user: str, toolkit: str, callback_url: str = "") -> tuple[int, dict]:
    """A hosted Connect Link for one app. The answer carries redirect_url (the
    page the account holder opens) and connected_account_id (INITIATED until
    they finish)."""
    code, session = call("POST", "/tool_router/session", json={"user_id": user, "toolkits": {"enable": [toolkit]}})
    session_id = str(session.get("session_id") or "")
    if code >= 400 or not session_id:
        return (code if code >= 400 else 502), {**session, "_stage": "session"}
    request = {"toolkit": toolkit}
    if callback_url:
        request["callback_url"] = callback_url
    code, link = call("POST", f"/tool_router/session/{path_id(session_id, 'session_id')}/link", json=request)
    if code < 400 and not (link.get("redirect_url") and link.get("connected_account_id")):
        return 502, {**link, "_stage": "link"}
    return code, link


def account(connected_account_id: str) -> tuple[int, dict]:
    return call("GET", f"/connected_accounts/{path_id(connected_account_id, 'connected_account_id')}")


def delete(connected_account_id: str) -> tuple[int, dict]:
    return call("DELETE", f"/connected_accounts/{path_id(connected_account_id, 'connected_account_id')}")


def proxy(connected_account_id: str, user: str, method: str, endpoint: str,
          body: dict | None = None, query: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    """Send one request to the connected app with the customer's token
    attached by Composio. Returns the provider's HTTP status and its JSON as
    {"_layer": "provider", "data": ...}; when Composio itself refused the call
    (bad key, connection not active), its status and {"_layer": "composio", ...}."""
    request: dict = {"connected_account_id": connected_account_id, "user_id": user, "endpoint": endpoint, "method": method}
    if body is not None:
        request["body"] = body
    if query:
        request["parameters"] = [{"name": k, "value": str(v), "type": "query"} for k, v in query.items()]
    if headers:
        request["parameters"] = request.get("parameters", []) + [{"name": k, "value": str(v), "type": "header"} for k, v in headers.items()]
    code, out = call("POST", "/tools/execute/proxy", json=request)
    if code >= 400:
        return code, {**out, "_layer": "composio"}
    try:
        status = int(out.get("status"))
    except (TypeError, ValueError):
        return 502, {**out, "_layer": "composio", "message": "composio returned no provider status"}
    data = out.get("data")
    return status, {"_layer": "provider", "data": data if isinstance(data, dict) else {"raw": data}}
