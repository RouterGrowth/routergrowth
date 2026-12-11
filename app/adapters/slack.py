"""Slack adapter (2026-12-03): the customer's own Slack workspace, connected through Composio
(toolkit `slack`, Composio-managed OAuth). Composio keeps and refreshes the token and forwards
RouterGrowth's request to the Slack Web API (app/adapters/composio.py, lifecycle in
app/adapters/connected.py, dispatch in app/adapters/connected_app.py). The connection acts as
the person who approved it: a message is posted as them, and only into channels they can see.

  slack.accounts  → every Slack connection the workspace holds. Free.
  slack.account   → a Connect Link for a named connection, its status, or its removal.
  slack.channels  → GET conversations.list: the channels the connected person can see, with
                    whether they are a member (posting needs membership).
  slack.message   → POST chat.postMessage into one channel (an id, or a name looked up with
                    conversations.list), optionally as a reply in a thread, then
                    chat.getPermalink for the message link."""

import re

from ..errors import err
from ..pricing import price
from . import composio
from .base import Outcome
from .connected_app import ConnectedApp, data, items, limit, text

KIND = "slack_account"
TOOLKIT = "slack"
API = "https://slack.com/api"
CALL_USD = 0.0
DEFAULT_CHANNELS = 200
MAX_CHANNELS = 1000
MAX_TEXT = 4000

ENDPOINTS: dict[str, list[str]] = {
    "slack.accounts": ["/connected_accounts/{id}"],
    "slack.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "slack.channels": ["/tools/execute/proxy"],
    "slack.message": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"slack.channels": DEFAULT_CHANNELS}

CHANNEL_ID = re.compile(r"^[CGD][A-Z0-9]{6,}$")
THREAD_TS = re.compile(r"^\d{9,11}\.\d{1,8}$")

_REVOKED = {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive", "no_permission_user"}
_FORBIDDEN = {"missing_scope", "not_in_channel", "restricted_action", "restricted_action_read_only_channel",
              "restricted_action_non_threadable_channel", "restricted_action_thread_only_channel", "is_archived",
              "ekm_access_denied", "team_access_not_granted", "access_denied", "cannot_reply_to_message"}
_MISSING = {"channel_not_found", "thread_not_found", "message_not_found", "user_not_found"}


def channel_name(value: str) -> str:
    return value.strip().lstrip("#").strip().lower()


class SlackAdapter(ConnectedApp):
    provider_slug = "slack"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "slack"
    APP, USE, WHAT = "Slack", "slack.channels", "the channel"
    HOLDER = "a member of the Slack workspace (a workspace that restricts apps may need an admin's approval)"
    IDENTITY = ("team", "user")
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    def unwrap(self, code: int, out: dict) -> tuple[int, dict]:
        inner = data(out)
        if code != 200 or inner.get("ok") is not False:
            return code, out
        error = str(inner.get("error") or "")
        if error in _REVOKED:
            return 401, out
        if error in _FORBIDDEN:
            return 403, out
        if error in _MISSING:
            return 404, out
        if error == "ratelimited":
            return 429, out
        return 400, out

    def detail(self, body: dict) -> str:
        inner = data(body)
        error = str(inner.get("error") or "").strip()
        needed = str(inner.get("needed") or "").strip()
        return (f"{error} (needs {needed})" if error and needed else error or super().detail(body))[:500]

    def _identify(self, connected_account_id: str, user: str) -> dict:
        code, body = composio.proxy(connected_account_id, user, "POST", f"{API}/auth.test")
        inner = data(body)
        if code != 200 or not inner.get("ok"):
            return {}
        return {k: v for k, v in {"team": str(inner.get("team") or "")[:120], "user": str(inner.get("user") or "")[:120],
                                  "team_url": str(inner.get("url") or "")[:200],
                                  "team_id": str(inner.get("team_id") or "")}.items() if v}

    def validate_data(self, capability: str, payload: dict) -> dict:
        if capability == "slack.channels":
            include = payload.get("include_private", True)
            if not isinstance(include, bool):
                raise err("invalid_request", "include_private must be true or false.")
            return {"query": channel_name(text(payload, "query", 80)), "include_private": include,
                    "member_only": bool(payload.get("member_only")),
                    "limit": limit(payload, DEFAULT_CHANNELS, MAX_CHANNELS)}
        channel = text(payload, "channel", 80, required=True)
        if not CHANNEL_ID.match(channel) and not re.match(r"^#?[a-z0-9][a-z0-9._-]{0,79}$", channel.strip().lower()):
            raise err("invalid_request", "channel must be a channel id (C0123ABCD) or a channel name such as #sales.")
        message = text(payload, "text", MAX_TEXT, required=True)
        thread = text(payload, "thread_ts", 24)
        if thread and not THREAD_TS.match(thread):
            raise err("invalid_request", "thread_ts must be the ts of the parent message, e.g. 1733228400.123456.")
        return {"channel": channel, "text": message, "thread_ts": thread,
                "unfurl_links": bool(payload.get("unfurl_links", False))}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        if capability == "slack.channels":
            return self._channels(row, payload)
        return self._message(row, payload)

    def _list(self, row: dict, include_private: bool, most: int) -> tuple[int, dict, list[dict]]:
        found: list[dict] = []
        cursor, code, body = "", 200, {}
        types = "public_channel,private_channel" if include_private else "public_channel"
        while len(found) < most:
            query = {"types": types, "exclude_archived": "true", "limit": 200, **({"cursor": cursor} if cursor else {})}
            code, body = self.call(row, "GET", f"{API}/conversations.list", query=query)
            if code != 200:
                return code, body, found
            inner = data(body)
            found += items(inner.get("channels"))
            cursor = str((inner.get("response_metadata") or {}).get("next_cursor") or "")
            if not cursor:
                break
        return 200, body, found

    def _channels(self, row: dict, payload: dict) -> tuple[int, dict]:
        most = MAX_CHANNELS if payload["query"] or payload["member_only"] else payload["limit"]
        code, body, found = self._list(row, payload["include_private"], most)
        if code != 200:
            return code, body
        rows = [{"channel_id": c.get("id") or "", "name": c.get("name") or "", "private": bool(c.get("is_private")),
                 "member": bool(c.get("is_member")), "members": c.get("num_members"),
                 "topic": str((c.get("topic") or {}).get("value") or "")[:300],
                 "purpose": str((c.get("purpose") or {}).get("value") or "")[:300]} for c in found]
        if payload["query"]:
            rows = [r for r in rows if payload["query"] in r["name"]]
        if payload["member_only"]:
            rows = [r for r in rows if r["member"]]
        return 200, {"_name": row["name"], "_layer": "provider", "_channels": rows[:payload["limit"]],
                     "_more": len(rows) > payload["limit"]}

    def _message(self, row: dict, payload: dict) -> tuple[int, dict]:
        channel, name = payload["channel"], ""
        if not CHANNEL_ID.match(channel):
            name = channel_name(channel)
            code, body, found = self._list(row, True, MAX_CHANNELS)
            if code != 200:
                return code, body
            match = next((c for c in found if str(c.get("name") or "").lower() == name), None)
            if not match:
                return self.guard(row, f"No channel named #{name} that this Slack connection can see: list them with "
                                       "slack.channels and pass channel_id.", code=404)
            channel = str(match.get("id"))
        body = {"channel": channel, "text": payload["text"], "unfurl_links": payload["unfurl_links"], "unfurl_media": True}
        if payload["thread_ts"]:
            body["thread_ts"] = payload["thread_ts"]
        code, out = self.call(row, "POST", f"{API}/chat.postMessage", body=body)
        if code != 200:
            return code, out
        ts = str(data(out).get("ts") or "")
        link = ""
        if ts:
            c, b = self.call(row, "GET", f"{API}/chat.getPermalink", query={"channel": channel, "message_ts": ts})
            link = str(data(b).get("permalink") or "") if c == 200 else ""
        return 200, {**out, "_sent": {"channel_id": channel, "channel": name, "ts": ts, "thread_ts": payload["thread_ts"],
                                      "permalink": link}}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == "slack.channels" and not body.get("_channels"):
            return Outcome("no_match", billable=False, detail="no channel matched")
        return Outcome("succeeded", billable=True)

    def normalize_data(self, capability: str, b: dict) -> dict:
        if capability == "slack.channels":
            rows = b.get("_channels") or []
            return {"account": b.get("_name") or "", "channels": rows, "count": len(rows),
                    "note": ("More channels match: narrow with query or raise limit. " if b.get("_more") else "") +
                            "Posting needs membership: a channel with member false has to be joined in Slack first."}
        sent = b.get("_sent") or {}
        return {"account": b.get("_name") or "", **sent, "posted": bool(sent.get("ts"))}
