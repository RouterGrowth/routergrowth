"""Gmail through Composio (2026-12-08): a Gmail or Google Workspace mailbox the customer connects
with Google's own sign-in, hosted by Composio (toolkit `gmail`, Composio's managed Google app,
which asks for https://mail.google.com/). Composio keeps and refreshes the token and forwards
RouterGrowth's request to the Gmail API (app/adapters/composio.py, lifecycle in connected.py,
mailbox rules in mailapp.py).

  gmail.accounts  → the mailboxes this workspace connected. Free.
  gmail.account   → a Connect Link for a named mailbox, its status, or its removal. Free.
  gmail.send      → POST users/me/messages/send with an RFC 822 message. A reply first reads
                    the parent's Message-ID, References and thread (one more call).
  gmail.messages  → GET users/me/messages (ids only), then one GET per message; a thread
                    (threads/{id}) or one message (messages/{id}) is a single call."""

import base64
import re
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import getaddresses

from ..errors import err
from . import composio
from .connected_app import data, items
from .mailapp import MAX_READ, PROXY_USD, MailApp, pricing, strip_tags

KIND = "gmail_account"
TOOLKIT = "gmail"
API = "https://gmail.googleapis.com/gmail/v1/users/me"
CALL_USD = 0.0 + PROXY_USD

ENDPOINTS: dict[str, list[str]] = {
    "gmail.accounts": ["/connected_accounts/{id}"],
    "gmail.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "gmail.send": ["/tools/execute/proxy"],
    "gmail.messages": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = {"gmail.accounts", "gmail.account", "gmail.send", "gmail.messages"}
PRICING = pricing("gmail", CALL_USD, CALL_USD)
LIMITS: dict[str, int] = {"gmail.messages": 10}

LABELS = {"inbox": "INBOX", "sent": "SENT", "drafts": "DRAFT", "draft": "DRAFT", "spam": "SPAM", "junk": "SPAM",
          "trash": "TRASH", "starred": "STARRED", "important": "IMPORTANT", "unread": "UNREAD"}


def _b64(value: str) -> str:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return ""


def _headers(payload: dict) -> dict[str, str]:
    return {str(h.get("name") or "").lower(): str(h.get("value") or "") for h in items(payload.get("headers"))}


def _bodies(part: dict, found: dict) -> None:
    """The first text/plain and text/html bodies of a message, and whether it carries files."""
    mime = str(part.get("mimeType") or "")
    if part.get("filename"):
        found["files"] = True
    elif mime in ("text/plain", "text/html") and mime not in found:
        content = (part.get("body") or {}).get("data")
        if isinstance(content, str) and content:
            found[mime] = _b64(content)
    for child in items(part.get("parts")):
        _bodies(child, found)


def _people(value: str) -> list[dict]:
    return [{"name": name, "email": address} for name, address in getaddresses([value or ""]) if address]


def message(m: dict) -> dict:
    """One Gmail message as gmail.messages returns it."""
    payload = m.get("payload") if isinstance(m.get("payload"), dict) else {}
    head, found = _headers(payload), {}
    _bodies(payload, found)
    html_body = found.get("text/html", "")
    try:
        sent_at = datetime.fromtimestamp(int(m.get("internalDate")) / 1000, timezone.utc).isoformat(
            timespec="seconds").replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError, OSError):
        sent_at = ""
    labels = [str(v) for v in m.get("labelIds") or [] if isinstance(v, str)]
    return {"message_id": str(m.get("id") or ""), "thread_id": str(m.get("threadId") or ""),
            "from": (_people(head.get("from", "")) or [{}])[0], "to": _people(head.get("to", "")),
            "cc": _people(head.get("cc", "")), "subject": head.get("subject", ""),
            "text": (found.get("text/plain") or strip_tags(html_body))[:MAX_READ], "html": html_body[:MAX_READ],
            "snippet": str(m.get("snippet") or ""), "sent_at": sent_at, "labels": labels,
            "unread": "UNREAD" in labels, "has_attachments": bool(found.get("files"))}


class GoogleMailAdapter(MailApp):
    provider_slug = "googlemail"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "gmail"
    APP, USE = "Gmail", "gmail.send and gmail.messages"
    HOLDER = ("the owner of the mailbox, signed in to Google as that address (a Google Workspace that restricts "
              "third-party apps may need its admin to allow the app first)")
    ENDPOINTS = ENDPOINTS
    CALL_USD = CALL_USD
    MAX_LIMIT = 25
    ID = re.compile(r"^[0-9a-fA-F]{8,32}$")
    context: dict = {}

    def _identify(self, connected_account_id: str, user: str) -> dict:
        code, body = composio.proxy(connected_account_id, user, "GET", f"{API}/profile")
        address = str(data(body).get("emailAddress") or "").strip().lower() if code == 200 else ""
        return {"mailbox": address[:320]} if address else {}

    def validate_read(self, out: dict) -> dict:
        if out["folder"] and not re.fullmatch(r"[a-z0-9_\-]{1,80}", out["folder"]):
            raise err("invalid_request", "folder must be a Gmail label: inbox, sent, drafts, spam, trash, starred, "
                                         "important, unread, or a label id.")
        return out

    def calls(self, capability: str, payload: dict) -> int:
        if capability == "gmail.send":
            return 2 if payload.get("in_reply_to") else 1
        return 1 if payload.get("message_id") or payload.get("thread_id") else 1 + int(payload.get("limit") or 1)

    def send(self, row: dict, payload: dict) -> tuple[int, dict]:
        made, thread, subject = 0, "", payload["subject"]
        mail = EmailMessage()
        if payload["in_reply_to"]:
            made += 1
            code, parent = self.call(row, "GET", f"{API}/messages/{payload['in_reply_to']}", query={"format": "metadata"})
            if code != 200:
                return code, parent
            inner = data(parent)
            head = _headers(inner.get("payload") if isinstance(inner.get("payload"), dict) else {})
            thread = str(inner.get("threadId") or "")
            parent_id = re.sub(r"[\r\n]+", " ", head.get("message-id", "")).strip()
            if parent_id:
                mail["In-Reply-To"] = parent_id
                mail["References"] = (re.sub(r"\s+", " ", head.get("references", "")).strip() + " " + parent_id).strip()
            if not subject:
                was = re.sub(r"[\r\n]+", " ", head.get("subject", "")).strip()
                subject = was if was.lower().startswith("re:") else f"Re: {was}".strip()
        if self.mailbox(row):
            mail["From"] = self.mailbox(row)
        for field in ("to", "cc", "bcc"):
            if payload[field]:
                mail[field.capitalize()] = ", ".join(payload[field])
        mail["Subject"] = subject
        if payload["text"].strip() or not payload["html"].strip():
            mail.set_content(payload["text"])
            if payload["html"].strip():
                mail.add_alternative(payload["html"], subtype="html")
        else:
            mail.set_content(payload["html"], subtype="html")
        body = {"raw": base64.urlsafe_b64encode(mail.as_bytes()).decode()}
        if thread:
            body["threadId"] = thread
        made += 1
        code, out = self.call(row, "POST", f"{API}/messages/send", body=body)
        if code != 200:
            return code, out
        sent = data(out)
        return 200, {**out, "_calls": made, "_mailbox": self.mailbox(row),
                     "_sent": {"message_id": str(sent.get("id") or ""), "thread_id": str(sent.get("threadId") or thread),
                               "in_reply_to": payload["in_reply_to"]}}

    def read(self, row: dict, payload: dict) -> tuple[int, dict]:
        done = {"_name": row["name"], "_layer": "provider", "_mailbox": self.mailbox(row)}
        if payload["message_id"]:
            code, out = self.call(row, "GET", f"{API}/messages/{payload['message_id']}", query={"format": "full"})
            return (code, out) if code != 200 else (200, {**done, "_calls": 1, "_messages": [message(data(out))]})
        if payload["thread_id"]:
            code, out = self.call(row, "GET", f"{API}/threads/{payload['thread_id']}", query={"format": "full"})
            if code != 200:
                return code, out
            found = [message(m) for m in items(data(out).get("messages"))]
            return 200, {**done, "_calls": 1, "_messages": found[-payload["limit"]:][::-1]}
        terms = [payload["search"]] if payload["search"] else []
        terms += [f"{field}:{payload[field]}" for field in ("from", "to") if payload[field]]
        if payload["after"]:
            terms.append(f"after:{int(datetime.fromisoformat(payload['after'].replace('Z', '+00:00')).timestamp())}")
        query: dict = {"maxResults": payload["limit"]}
        if terms:
            query["q"] = " ".join(terms)
        if payload["folder"]:
            query["labelIds"] = LABELS.get(payload["folder"], payload["folder"])
        if payload["cursor"]:
            query["pageToken"] = payload["cursor"]
        code, listed = self.call(row, "GET", f"{API}/messages", query=query)
        if code != 200:
            return code, listed
        made, found = 1, []
        for ref in items(data(listed).get("messages"))[:payload["limit"]]:
            if not self.ID.match(str(ref.get("id") or "")):
                continue
            made += 1
            code, out = self.call(row, "GET", f"{API}/messages/{ref['id']}", query={"format": "full"})
            if code == 404:
                continue
            if code != 200:
                return code, out
            found.append(message(data(out)))
        return 200, {**done, "_calls": made, "_messages": found, "_cursor": str(data(listed).get("nextPageToken") or "")}

    def received(self, account: str, after_iso: str, most: int = 50) -> list[dict]:
        """The emails that landed in one connected mailbox's inbox since after_iso, as the
        gmail.received event carries them (headers and snippet, no body). Nothing pushes a
        reply to us, so a sequence that sends from Gmail asks when it runs. Empty when the
        mailbox is not connected or Google does not answer: the caller asks again next run."""
        row = self._resolve(account)
        if (row.get("meta") or {}).get("status") != "OK":
            return []
        stamp = int(datetime.fromisoformat(after_iso.replace("Z", "+00:00")).timestamp())
        code, listed = self.call(row, "GET", f"{API}/messages",
                                 query={"maxResults": most, "labelIds": "INBOX", "q": f"after:{stamp}"})
        if code != 200:
            return []
        found = []
        for ref in items(data(listed).get("messages"))[:most]:
            if not self.ID.match(str(ref.get("id") or "")):
                continue
            code, out = self.call(row, "GET", f"{API}/messages/{ref['id']}", query={"format": "metadata"})
            if code != 200:
                continue
            m = message(data(out))
            found.append({"account": row["name"], "account_id": str(row["external_id"]), "message_id": m["message_id"],
                          "thread_id": m["thread_id"], "from": m["from"], "to": m["to"], "cc": m["cc"],
                          "subject": m["subject"], "text": m["snippet"], "sent_at": m["sent_at"],
                          "has_attachments": m["has_attachments"]})
        return found
