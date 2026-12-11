"""Microsoft Teams adapter (2026-12-03): the customer's own Teams, connected through Composio
(toolkit `microsoft_teams`, Composio-managed Microsoft sign-in). Composio keeps and refreshes the
token and forwards RouterGrowth's request to Microsoft Graph (app/adapters/composio.py, lifecycle
in app/adapters/connected.py, dispatch in app/adapters/connected_app.py). The connection acts as
the person who approved it: a message is posted as them, in teams they belong to.

  teams.accounts  → every Teams connection the workspace holds. Free.
  teams.account   → a Connect Link for a named connection, its status, or its removal.
  teams.channels  → GET /me/joinedTeams, then GET /teams/{id}/channels for each: the teams and
                    channels the connected person can post in.
  teams.message   → POST /teams/{team}/channels/{channel}/messages (or .../messages/{id}/replies
                    for a reply), as plain text or HTML. Team and channel by id, or by name."""

import html
import re

from ..errors import err
from ..pricing import price
from . import composio
from .base import Outcome
from .connected_app import ConnectedApp, data, items, limit, text

KIND = "teams_account"
TOOLKIT = "microsoft_teams"
API = "https://graph.microsoft.com/v1.0"
CALL_USD = 0.0
DEFAULT_TEAMS = 25
MAX_TEAMS = 50
MAX_TEXT = 20_000

ENDPOINTS: dict[str, list[str]] = {
    "teams.accounts": ["/connected_accounts/{id}"],
    "teams.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "teams.channels": ["/tools/execute/proxy"],
    "teams.message": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"teams.channels": DEFAULT_TEAMS}

GUID = re.compile(r"^[0-9a-fA-F-]{36}$")
CHANNEL = re.compile(r"^19:[A-Za-z0-9_\-.@]+$")
MESSAGE = re.compile(r"^\d{10,20}$")
FORMATS = ("text", "html")


def _same(a, b) -> bool:
    return str(a or "").strip().lower() == str(b or "").strip().lower()


class TeamsAdapter(ConnectedApp):
    provider_slug = "teams"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "teams"
    APP, USE, WHAT = "Microsoft Teams", "teams.channels", "that team or channel"
    HOLDER = "a member of the Microsoft 365 organization (an organization that restricts apps may need an admin's approval)"
    IDENTITY = ("user",)
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    def _identify(self, connected_account_id: str, user: str) -> dict:
        code, body = composio.proxy(connected_account_id, user, "GET", f"{API}/me")
        inner = data(body) if code == 200 else {}
        who = str(inner.get("mail") or inner.get("userPrincipalName") or inner.get("displayName") or "").strip()
        return {"user": who[:200]} if who else {}

    def validate_data(self, capability: str, payload: dict) -> dict:
        team = text(payload, "team", 120)
        if capability == "teams.channels":
            return {"team": team, "limit": limit(payload, DEFAULT_TEAMS, MAX_TEAMS)}
        channel = text(payload, "channel", 200)
        team = text(payload, "team_id", 64) or team
        channel = text(payload, "channel_id", 200) or channel
        if not team or not channel:
            raise err("invalid_request", "Say where to post: team (or team_id) and channel (or channel_id), as teams.channels lists them.")
        message = text(payload, "text", MAX_TEXT, required=True)
        fmt = str(payload.get("format") or "text")
        if fmt not in FORMATS:
            raise err("invalid_request", "format must be text or html.")
        reply_to = text(payload, "reply_to", 24)
        if reply_to and not MESSAGE.match(reply_to):
            raise err("invalid_request", "reply_to must be the id of the channel message to answer (digits).")
        return {"team": team, "channel": channel, "text": message, "format": fmt, "reply_to": reply_to}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        if capability == "teams.channels":
            return self._channels(row, payload)
        return self._message(row, payload)

    def _teams(self, row: dict) -> tuple[int, dict, list[dict]]:
        code, body = self.call(row, "GET", f"{API}/me/joinedTeams")
        return code, body, items(data(body).get("value")) if code == 200 else []

    def _channel_list(self, row: dict, team_id: str) -> tuple[int, dict, list[dict]]:
        code, body = self.call(row, "GET", f"{API}/teams/{team_id}/channels")
        return code, body, items(data(body).get("value")) if code == 200 else []

    def _channels(self, row: dict, payload: dict) -> tuple[int, dict]:
        code, body, teams = self._teams(row)
        if code != 200:
            return code, body
        if payload["team"]:
            teams = [t for t in teams if _same(t.get("id"), payload["team"]) or _same(t.get("displayName"), payload["team"])]
        out, skipped = [], 0
        for t in teams[:payload["limit"]]:
            c, b, channels = self._channel_list(row, str(t.get("id")))
            if c != 200:
                skipped += 1
            out.append({"team_id": t.get("id") or "", "name": t.get("displayName") or "",
                        "description": str(t.get("description") or "")[:300], "readable": c == 200,
                        "channels": [{"channel_id": ch.get("id") or "", "name": ch.get("displayName") or "",
                                      "type": ch.get("membershipType") or "", "url": ch.get("webUrl") or ""} for ch in channels]})
        return 200, {"_name": row["name"], "_layer": "provider", "_teams": out, "_total": len(teams), "_skipped": skipped}

    def _where(self, row: dict, payload: dict) -> tuple[tuple[str, str, str, str] | None, tuple[int, dict] | None]:
        """(team id, channel id, team name, channel name) from ids or names."""
        team, channel = payload["team"], payload["channel"]
        team_name = channel_name = ""
        if not GUID.match(team):
            code, body, teams = self._teams(row)
            if code != 200:
                return None, (code, body)
            match = next((t for t in teams if _same(t.get("displayName"), team)), None)
            if not match:
                return None, self.guard(row, f"The connected account is in no team named \"{team}\": list them with teams.channels.", 404)
            team, team_name = str(match.get("id")), str(match.get("displayName") or "")
        if not CHANNEL.match(channel):
            code, body, channels = self._channel_list(row, team)
            if code != 200:
                return None, (code, body)
            match = next((c for c in channels if _same(c.get("displayName"), channel.lstrip("#"))), None)
            if not match:
                return None, self.guard(row, f"No channel named \"{channel}\" in that team: list them with teams.channels.", 404)
            channel, channel_name = str(match.get("id")), str(match.get("displayName") or "")
        return (team, channel, team_name, channel_name), None

    def _message(self, row: dict, payload: dict) -> tuple[int, dict]:
        where, refusal = self._where(row, payload)
        if refusal:
            return refusal
        team, channel, team_name, channel_name = where
        content = payload["text"] if payload["format"] == "html" else html.escape(payload["text"]).replace("\n", "<br>")
        path = f"{API}/teams/{team}/channels/{channel}/messages"
        if payload["reply_to"]:
            path += f"/{payload['reply_to']}/replies"
        code, out = self.call(row, "POST", path, body={"body": {"contentType": "html", "content": content}})
        if code not in (200, 201):
            return code, out
        inner = data(out)
        return 200, {**out, "_sent": {"team_id": team, "channel_id": channel, "team": team_name, "channel": channel_name,
                                      "message_id": inner.get("id") or "", "reply_to": payload["reply_to"],
                                      "url": inner.get("webUrl") or ""}}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == "teams.channels" and not body.get("_teams"):
            return Outcome("no_match", billable=False, detail="the connected account is in no matching team")
        return Outcome("succeeded", billable=True)

    def normalize_data(self, capability: str, b: dict) -> dict:
        if capability == "teams.channels":
            rows = b.get("_teams") or []
            note = []
            if (b.get("_total") or 0) > len(rows):
                note.append(f"{b['_total'] - len(rows)} more teams not read: narrow with team or raise limit.")
            if b.get("_skipped"):
                note.append(f"{b['_skipped']} team(s) refused the channel listing.")
            return {"account": b.get("_name") or "", "teams": rows, "count": len(rows),
                    "channels": sum(len(t["channels"]) for t in rows), "note": " ".join(note)}
        sent = b.get("_sent") or {}
        return {"account": b.get("_name") or "", **sent, "posted": bool(sent.get("message_id"))}
