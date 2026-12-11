"""Microsoft mailboxes through Composio (2026-12-08): an Outlook or Microsoft 365 mailbox the
customer connects with Microsoft's own sign-in, hosted by Composio (toolkit `outlook`, Composio's
managed Microsoft app, which asks for Mail.Read, Mail.ReadWrite and Mail.Send among others).
Composio keeps and refreshes the token and forwards RouterGrowth's request to Microsoft Graph
(app/adapters/composio.py, lifecycle in connected.py, mailbox rules in mailapp.py).

  outlook.accounts  → the mailboxes connected this way. Free.
  outlook.account   → a Connect Link for a named mailbox, its status, or its removal. Free.
  outlook.send      → a new email is written as a draft (POST /me/messages) and sent
                      (POST /me/messages/{id}/send), so the answer carries its id and thread.
                      A reply is one call: POST /me/messages/{id}/reply.
  outlook.messages  → GET /me/messages or /me/mailFolders/{folder}/messages, bodies included,
                      one call a page; GET /me/messages/{id} for one message."""

import re
from urllib.parse import quote as urlquote

from ..errors import err
from . import composio
from .connected_app import data, items
from .mailapp import MAX_READ, PROXY_USD, MailApp, pricing, strip_tags

KIND = "outlook_account"
TOOLKIT = "outlook"
API = "https://graph.microsoft.com/v1.0"
CALL_USD = 0.0 + PROXY_USD

ENDPOINTS: dict[str, list[str]] = {
    "outlook.accounts": ["/connected_accounts/{id}"],
    "outlook.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "outlook.send": ["/tools/execute/proxy"],
    "outlook.messages": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set(ENDPOINTS)
PRICING = pricing("outlook", CALL_USD, 0.0, send_calls=2)
LIMITS: dict[str, int] = {"outlook.messages": 10}

FOLDERS = {"inbox": "inbox", "sent": "sentitems", "sentitems": "sentitems", "drafts": "drafts", "draft": "drafts",
           "spam": "junkemail", "junk": "junkemail", "junkemail": "junkemail", "trash": "deleteditems",
           "deleted": "deleteditems", "deleteditems": "deleteditems", "archive": "archive"}
SELECT = ("id,conversationId,internetMessageId,subject,from,toRecipients,ccRecipients,receivedDateTime,sentDateTime,"
          "bodyPreview,body,hasAttachments,isRead,isDraft")
EPOCH = "1900-01-01T00:00:00Z"
IMMUTABLE = {"Prefer": 'IdType="ImmutableId"'}


def _person(value) -> dict:
    inner = (value or {}).get("emailAddress") if isinstance(value, dict) else None
    inner = inner if isinstance(inner, dict) else {}
    return {"name": str(inner.get("name") or ""), "email": str(inner.get("address") or "")}


def _recipients(addresses: list[str]) -> list[dict]:
    return [{"emailAddress": {"address": a}} for a in addresses]


def _content(payload: dict) -> dict:
    if payload["html"].strip():
        return {"contentType": "HTML", "content": payload["html"]}
    return {"contentType": "Text", "content": payload["text"]}


def message(m: dict) -> dict:
    """One Graph message as outlook.messages returns it."""
    body = m.get("body") if isinstance(m.get("body"), dict) else {}
    content, is_html = str(body.get("content") or ""), str(body.get("contentType") or "").lower() == "html"
    return {"message_id": str(m.get("id") or ""), "thread_id": str(m.get("conversationId") or ""),
            "from": _person(m.get("from")), "to": [_person(p) for p in items(m.get("toRecipients"))],
            "cc": [_person(p) for p in items(m.get("ccRecipients"))], "subject": str(m.get("subject") or ""),
            "text": (strip_tags(content) if is_html else content)[:MAX_READ], "html": content[:MAX_READ] if is_html else "",
            "snippet": str(m.get("bodyPreview") or ""), "sent_at": str(m.get("receivedDateTime") or m.get("sentDateTime") or ""),
            "unread": m.get("isRead") is False, "draft": bool(m.get("isDraft")),
            "has_attachments": bool(m.get("hasAttachments"))}


class OutlookAdapter(MailApp):
    provider_slug = "outlook"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "outlook"
    APP, USE = "Microsoft mailbox", "outlook.send and outlook.messages"
    HOLDER = ("the owner of the mailbox, signed in to Microsoft as that address (a Microsoft 365 organization that "
              "restricts apps may need its admin's approval first)")
    ENDPOINTS = ENDPOINTS
    CALL_USD = CALL_USD
    MAX_LIMIT = 50
    ID = re.compile(r"^[A-Za-z0-9_\-=]{20,600}$")
    context: dict = {}

    def _identify(self, connected_account_id: str, user: str) -> dict:
        code, body = composio.proxy(connected_account_id, user, "GET", f"{API}/me")
        inner = data(body) if code == 200 else {}
        address = str(inner.get("mail") or inner.get("userPrincipalName") or "").strip().lower()
        return {"mailbox": address[:320]} if address else {}

    def call(self, row: dict, method: str, url: str, body=None, query=None, headers=None) -> tuple[int, dict]:
        """Graph changes a message's id when it moves folder (a draft once sent lands in Sent Items)
        unless the caller asks for immutable ids. Every call asks, so the message_id outlook.send
        returns still reads and still takes a reply afterwards."""
        return super().call(row, method, url, body=body, query=query, headers={**IMMUTABLE, **(headers or {})})

    def validate_read(self, out: dict) -> dict:
        if out["folder"] and out["folder"] not in FOLDERS:
            raise err("invalid_request", "folder must be one of inbox, sent, drafts, spam, trash or archive.")
        if out["thread_id"] and (out["search"] or out["to"]):
            raise err("invalid_request", "thread_id cannot be combined with search or to: read the thread, then filter it.")
        if out["cursor"] and not out["cursor"].startswith(f"{API}/me/"):
            raise err("invalid_request", "cursor must be the cursor a previous outlook.messages call returned.")
        return out

    def calls(self, capability: str, payload: dict) -> int:
        return 2 if capability == "outlook.send" and not payload.get("in_reply_to") else 1

    def send(self, row: dict, payload: dict) -> tuple[int, dict]:
        people = {f"{field}Recipients": _recipients(payload[field]) for field in ("to", "cc", "bcc") if payload[field]}
        done = {"_mailbox": self.mailbox(row)}
        if payload["in_reply_to"]:
            parent = urlquote(payload["in_reply_to"], safe="")
            code, out = self.call(row, "POST", f"{API}/me/messages/{parent}/reply",
                                  body={"message": {"body": _content(payload), **people}})
            if code >= 300:
                return max(code, 400), out
            return 200, {**out, **done, "_calls": 1,
                         "_sent": {"in_reply_to": payload["in_reply_to"],
                                   "note": "Sent as a reply in the parent's thread. Microsoft returns no id for a reply: "
                                           "read outlook.messages with folder sent to find it."}}
        code, draft = self.call(row, "POST", f"{API}/me/messages",
                                body={"subject": payload["subject"], "body": _content(payload), **people})
        if code >= 300:
            return max(code, 400), draft
        made = data(draft)
        draft_id = str(made.get("id") or "")
        if not self.ID.match(draft_id):
            return self.guard(row, "Microsoft created no draft to send: nothing was sent.", code=502)
        code, out = self.call(row, "POST", f"{API}/me/messages/{urlquote(draft_id, safe='')}/send")
        if code >= 300:
            return max(code, 400), {**out, "_draft": draft_id}
        return 200, {**out, **done, "_calls": 2,
                     "_sent": {"message_id": draft_id, "thread_id": str(made.get("conversationId") or "")}}

    def refused(self, code: int, body: dict):
        outcome = super().refused(code, body)
        if body.get("_draft"):
            outcome.detail += " The email was not sent; it is left in the mailbox's Drafts folder."
        return outcome

    def read(self, row: dict, payload: dict) -> tuple[int, dict]:
        done = {"_name": row["name"], "_layer": "provider", "_mailbox": self.mailbox(row), "_calls": 1}
        if payload["message_id"]:
            code, out = self.call(row, "GET", f"{API}/me/messages/{urlquote(payload['message_id'], safe='')}",
                                  query={"$select": SELECT})
            return (code, out) if code != 200 else (200, {**done, "_messages": [message(data(out))]})
        if payload["cursor"]:
            code, out = self.call(row, "GET", payload["cursor"])
        else:
            base = f"{API}/me/mailFolders/{FOLDERS[payload['folder']]}/messages" if payload["folder"] else f"{API}/me/messages"
            query: dict = {"$top": payload["limit"], "$select": SELECT}
            if payload["search"] or payload["to"]:
                terms = [payload["search"].replace('"', " ")] if payload["search"] else []
                terms += [f"{field}:{payload[field]}" for field in ("from", "to") if payload[field]]
                if payload["after"]:
                    terms.append(f"received>={payload['after'][:10]}")
                query["$search"] = '"' + " ".join(terms).strip() + '"'
            else:
                clauses = [f"receivedDateTime ge {payload['after'] or EPOCH}"]
                if payload["from"]:
                    clauses.append("from/emailAddress/address eq '" + payload["from"].replace("'", "''") + "'")
                if payload["thread_id"]:
                    clauses.append("conversationId eq '" + payload["thread_id"].replace("'", "''") + "'")
                query["$filter"], query["$orderby"] = " and ".join(clauses), "receivedDateTime desc"
            code, out = self.call(row, "GET", base, query=query)
        if code != 200:
            return code, out
        inner = data(out)
        cursor = str(inner.get("@odata.nextLink") or "")
        return 200, {**done, "_messages": [message(m) for m in items(inner.get("value"))],
                     "_cursor": cursor if cursor.startswith(f"{API}/me/") else ""}
