"""Mailboxes connected through Composio (2026-12-08): what the Google and Microsoft mailbox
adapters share on top of ConnectedApp (app/adapters/googlemail.py, app/adapters/outlook.py).
Not an adapter and not in LIVE_ADAPTERS."""

import re
from datetime import datetime, timezone

from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse
from .connected_app import ConnectedApp, limit

EMAIL = re.compile(r"[^@\s<>,;\"]+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+")
MAX_RECIPIENTS = 50
MAX_SUBJECT = 500
MAX_BODY = 500_000
MAX_READ = 200_000
DEFAULT_LIMIT = 10
PROXY_USD = 0.0


def pricing(ns: str, call_usd: float, per_message_usd: float, send_calls: int = 1) -> dict[str, dict[str, int]]:
    """The price table of a mailbox app whose every request costs call_usd; a new email takes send_calls of them."""
    return {f"{ns}.accounts": {"base": 0, "per_result": 0}, f"{ns}.account": {"base": 0, "per_result": 0},
            f"{ns}.send": {"base": price(send_calls * call_usd), "per_result": 0},
            f"{ns}.messages": {"base": price(call_usd), "per_result": per_result(per_message_usd)}}


def iso(value) -> str:
    """A caller's timestamp as UTC ISO 8601, or invalid_request."""
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
    except (ValueError, OverflowError):
        raise err("invalid_request", "after must be an ISO 8601 timestamp with a timezone, e.g. 2026-12-01T09:00:00Z.")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def strip_tags(html_text: str) -> str:
    """HTML as the text a person reads: enough for an agent to triage a reply."""
    import html as _html
    out = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", " ", html_text or "")
    out = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|li|h[1-6])>", "\n", out)
    out = _html.unescape(re.sub(r"<[^>]+>", "", out))
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t\r\f\v]+", " ", out)).strip()


class MailApp(ConnectedApp):
    """A mailbox app. The adapter sets CALL_USD, MAX_LIMIT and ID (the shape of a message id),
    and writes send(row, payload), read(row, payload) and the read's own filter checks."""

    CALL_USD: float = 0.0
    MAX_LIMIT = 25
    ID: re.Pattern = re.compile(r"^[A-Za-z0-9_\-=]{6,600}$")
    IDENTITY = ("mailbox",)
    WHAT = "that message"
    context: dict = {}

    def message_id(self, value, field: str) -> str:
        if value in (None, ""):
            return ""
        if not isinstance(value, str) or not self.ID.match(value.strip()):
            raise err("invalid_request", f"{field} must be one id as {self.NS}.messages returns it.")
        return value.strip()

    def validate_data(self, capability: str, payload: dict) -> dict:
        if capability == f"{self.NS}.send":
            return self.validate_send(payload)
        for field in ("cursor", "search", "from", "to", "folder"):
            if field in payload and payload[field] is not None and not isinstance(payload[field], str):
                raise err("invalid_request", f"{field} must be a string.")
        out = {"message_id": self.message_id(payload.get("message_id"), "message_id"),
               "thread_id": self.message_id(payload.get("thread_id"), "thread_id"),
               "search": str(payload.get("search") or "").strip()[:500],
               "from": str(payload.get("from") or "").strip()[:320], "to": str(payload.get("to") or "").strip()[:320],
               "folder": str(payload.get("folder") or "").strip().lower()[:80],
               "cursor": str(payload.get("cursor") or "").strip()[:4000],
               "after": iso(payload["after"]) if payload.get("after") else "",
               "limit": limit(payload, DEFAULT_LIMIT, self.MAX_LIMIT)}
        for field in ("from", "to"):
            if out[field] and not EMAIL.fullmatch(out[field]):
                raise err("invalid_request", f"{field} must be one email address.")
        return self.validate_read(out)

    def validate_read(self, out: dict) -> dict:
        return out

    def validate_send(self, payload: dict) -> dict:
        out: dict = {}
        for field in ("to", "cc", "bcc"):
            values = payload.get(field) or []
            if isinstance(values, str):
                values = [values]
            if not isinstance(values, list) or (field == "to" and not values):
                raise err("invalid_request", f"{field} must be an array of email addresses; to must not be empty.")
            if any(not isinstance(v, str) or not EMAIL.fullmatch(v.strip()) for v in values):
                raise err("invalid_request", f"{field} must contain valid email addresses.")
            out[field] = [v.strip() for v in values]
        if sum(len(out[f]) for f in ("to", "cc", "bcc")) > MAX_RECIPIENTS:
            raise err("invalid_request", f"At most {MAX_RECIPIENTS} recipients across to, cc and bcc are allowed.")
        for field in ("subject", "text", "html"):
            if payload.get(field) is not None and not isinstance(payload[field], str):
                raise err("invalid_request", f"{field} must be a string.")
        subject = re.sub(r"[\r\n]+", " ", payload.get("subject") or "").strip()
        if len(subject) > MAX_SUBJECT:
            raise err("invalid_request", f"subject holds {len(subject)} characters; the most is {MAX_SUBJECT}.")
        text, html_body = payload.get("text") or "", payload.get("html") or ""
        if not (text.strip() or html_body.strip()):
            raise err("invalid_request", "text or html is required.")
        if len(text) > MAX_BODY or len(html_body) > MAX_BODY:
            raise err("invalid_request", f"text and html hold {MAX_BODY} characters each at most.")
        return {**out, "subject": subject, "text": text, "html": html_body,
                "in_reply_to": self.message_id(payload.get("in_reply_to"), "in_reply_to")}

    def calls(self, capability: str, payload: dict) -> int:
        """How many requests a run makes at most, before it runs."""
        return 1

    def quote(self, capability: str, payload: dict) -> Quote:
        if self.is_connection(capability) or not self.CALL_USD:
            return Quote(price_micro=0)
        return Quote(price_micro=price(self.calls(capability, payload) * self.CALL_USD))

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if self.is_connection(capability) or response.status_code >= 400:
            return 0, "estimated"
        made = response.payload.get("_calls")
        return round((made if isinstance(made, int) else 1) * self.CALL_USD * 1_000_000), "estimated"

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        if capability == f"{self.NS}.send":
            return self.send(row, payload)
        return self.read(row, payload)

    def send(self, row: dict, payload: dict) -> tuple[int, dict]:
        raise NotImplementedError

    def read(self, row: dict, payload: dict) -> tuple[int, dict]:
        raise NotImplementedError

    @staticmethod
    def mailbox(row: dict) -> str:
        return str((row.get("meta") or {}).get("mailbox") or "")

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == f"{self.NS}.send":
            return Outcome("succeeded", billable=True)
        return Outcome("succeeded", billable=True, detail="" if body.get("_messages") else "no email matched")

    def normalize_data(self, capability: str, b: dict) -> dict:
        if capability == f"{self.NS}.send":
            sent = b.get("_sent") or {}
            return {"account": b.get("_name") or "", "mailbox": b.get("_mailbox") or "",
                    "message_id": sent.get("message_id") or "", "thread_id": sent.get("thread_id") or "",
                    "in_reply_to": sent.get("in_reply_to") or "", "sent": True,
                    "note": sent.get("note") or f"Replies arrive in {self.NS}.messages; pass thread_id to read the thread."}
        rows = b.get("_messages") or []
        return {"account": b.get("_name") or "", "mailbox": b.get("_mailbox") or "", "messages": rows,
                "count": len(rows), "cursor": b.get("_cursor") or ""}
