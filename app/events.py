"""Workspace events: what providers push about a workspace's inboxes and
connected accounts, normalized into one stream."""

import base64
import hashlib
import hmac
import logging
import time
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .config import get_settings
from . import access, bounces
from .errors import err
from .html_text import read_body
from .models import OrganizationResource, ProviderWebhook, WorkspaceEvent

log = logging.getLogger("routergrowth.events")

RETENTION_DAYS = 30
MAX_TEXT = 20_000
SVIX_TOLERANCE_S = 300

EVENT_TYPES: dict[str, str] = {
    "email.received": "An email landed in one of the workspace's inboxes.",
    "email.delivered": "The recipient's mail server accepted an email the workspace sent.",
    "email.bounced": "An email the workspace sent bounced.",
    "email.complained": "A recipient marked an email the workspace sent as spam.",
    "email.rejected": "An email the workspace sent was refused before it left.",
    "gmail.received": "An email landed in a connected Gmail account.",
    "linkedin.message_received": "Someone sent a message to a connected LinkedIn account.",
    "linkedin.new_connection": ("A connected LinkedIn account has a new connection, usually an accepted invitation. "
                                "LinkedIn has no live signal for this: it can arrive up to 8 hours late."),
    "instagram.message_received": "Someone sent a message to a connected Instagram account.",
    "whatsapp.message_received": "Someone sent a message to a connected WhatsApp account.",
    "account.disconnected": "A connected account lost its session and needs a new sign-in before it can send or read.",
    "account.reconnected": "A connected account is back after a new sign-in.",
    "email.dmarc_report": ("A DMARC aggregate report arrived for a domain the workspace monitors with "
                           "email.dmarc_monitor: the reporter, the period, messages, DMARC pass and fail."),
}

AGENTMAIL_EVENTS: dict[str, tuple[str, str]] = {
    "message.received": ("email.received", "message"),
    "message.delivered": ("email.delivered", "delivery"),
    "message.bounced": ("email.bounced", "bounce"),
    "message.complained": ("email.complained", "complaint"),
    "message.rejected": ("email.rejected", "reject"),
}
UNIPILE_SOURCES: dict[str, list[str]] = {
    "messaging": ["message_received"],
    "users": ["new_relation"],
    "email": ["mail_received"],
    "account_status": ["credentials", "error", "stopped", "reconnected"],
}
DISCONNECTED = {"CREDENTIALS", "ERROR", "STOPPED"}


def _text(value) -> str:
    return str(value or "")[:MAX_TEXT]


def _addresses(value) -> list[str]:
    """Recipients as plain addresses: AgentMail sends strings on some events
    and {address, status} objects on bounces."""
    out = []
    for v in value if isinstance(value, list) else [value] if value else []:
        addr = v.get("address") if isinstance(v, dict) else v
        if addr:
            out.append(str(addr))
    return out



def record(db: Session, organization_id: str, type_: str, provider: str, provider_event_id: str | None,
           data: dict) -> WorkspaceEvent | None:
    """Store one event and queue its deliveries. None when the provider
    already sent this one (a retry)."""
    from . import webhooks

    if provider_event_id and db.query(WorkspaceEvent.id).filter_by(
            provider=provider, provider_event_id=provider_event_id).first():
        return None
    event = WorkspaceEvent(organization_id=organization_id, type=type_, provider=provider,
                           provider_event_id=provider_event_id, data=data)
    db.add(event)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return None
    delivery_ids = webhooks.enqueue(db, event)
    db.commit()
    webhooks.kick(delivery_ids)
    return event


def payload(event: WorkspaceEvent) -> dict:
    created = event.created_at if event.created_at.tzinfo else event.created_at.replace(tzinfo=timezone.utc)
    return {"id": event.id, "type": event.type,
            "created_at": created.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "data": event.data or {}}


def parse_types(types) -> list[str]:
    """Event type names from a list or a comma-separated string; refuses unknown ones."""
    if isinstance(types, str):
        types = types.split(",")
    names = sorted({str(t).strip() for t in types or [] if str(t).strip() and str(t).strip() != "*"})
    unknown = [n for n in names if n not in EVENT_TYPES]
    if unknown:
        raise err("invalid_request", f"Unknown event type(s): {', '.join(unknown)}. Known: {', '.join(EVENT_TYPES)}.")
    return names


def listing(db: Session, organization_id: str, after: str | None = None, since: str | None = None,
            types=None, limit: int = 50) -> dict:
    """Events oldest first, after a cursor. `after` is the id of the last
    event the caller read; `since` an ISO 8601 timestamp to start from."""
    limit = max(1, min(int(limit or 50), 200))
    q = db.query(WorkspaceEvent).filter(WorkspaceEvent.organization_id == organization_id)
    names = parse_types(types)
    if names:
        q = q.filter(WorkspaceEvent.type.in_(names))
    if after:
        if not str(after).startswith("evt_"):
            raise err("invalid_request", "after must be an event id (evt_...), the next_after of the previous page.")
        cursor = db.get(WorkspaceEvent, after)
        if cursor is not None and cursor.organization_id == organization_id:
            q = q.filter(or_(WorkspaceEvent.created_at > cursor.created_at,
                             and_(WorkspaceEvent.created_at == cursor.created_at, WorkspaceEvent.id > cursor.id)))
    elif since:
        try:
            start = datetime.fromisoformat(str(since).strip().replace("Z", "+00:00"))
        except ValueError:
            raise err("invalid_request", "since must be an ISO 8601 timestamp, e.g. 2026-10-03T09:00:00Z.")
        q = q.filter(WorkspaceEvent.created_at >= (start if start.tzinfo else start.replace(tzinfo=timezone.utc)))
    q = q.order_by(WorkspaceEvent.created_at, WorkspaceEvent.id)
    visible = access.event_filter(db, organization_id)
    if visible is None:
        rows = q.limit(limit + 1).all()
        items = rows[:limit]
        return {"items": [payload(e) for e in items], "count": len(items), "has_more": len(rows) > limit,
                "next_after": items[-1].id if items else (after or None)}
    items, last, more = [], None, False
    for e in q.yield_per(500):
        if len(items) == limit:
            more = True
            break
        last = e
        if visible(e.data):
            items.append(e)
    return {"items": [payload(e) for e in items], "count": len(items), "has_more": more,
            "next_after": last.id if last is not None else (after or None)}


def prune(db: Session) -> int:
    """Drop events (and their deliveries) older than RETENTION_DAYS."""
    from .models import WebhookDelivery

    cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
    db.query(WebhookDelivery).filter(WebhookDelivery.created_at < cutoff).delete(synchronize_session=False)
    n = db.query(WorkspaceEvent).filter(WorkspaceEvent.created_at < cutoff).delete(synchronize_session=False)
    db.commit()
    return n



def verify_svix(secret: str, headers, body: bytes, now: float | None = None) -> bool:
    """Svix signature check: HMAC-SHA256 over "<id>.<timestamp>.<body>" with
    the base64 part of the whsec_ secret; the header lists one or more
    "v1,<base64>" signatures separated by spaces."""
    msg_id, stamp, given = headers.get("svix-id"), headers.get("svix-timestamp"), headers.get("svix-signature")
    if not (secret and msg_id and stamp and given):
        return False
    try:
        if abs((now or time.time()) - int(stamp)) > SVIX_TOLERANCE_S:
            return False
        key = base64.b64decode(secret.removeprefix("whsec_"))
    except (ValueError, TypeError):
        return False
    signed = f"{msg_id}.{stamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return any(hmac.compare_digest(expected, part.split(",", 1)[1])
               for part in given.split() if part.startswith("v1,"))


def agentmail_secret(db: Session) -> str:
    row = db.query(ProviderWebhook).filter_by(provider="agentmail", source="events").first()
    return (row.secret or "") if row else ""


def resend_secret(db: Session) -> str:
    """Signing secret of the Resend webhook that carries DMARC reports (app/dmarc.py)."""
    row = db.query(ProviderWebhook).filter_by(provider="resend", source="receiving").first()
    return (row.secret or "") if row else ""


def _inbox_row(db: Session, inbox_id: str) -> OrganizationResource | None:
    key = str(inbox_id or "").lower()
    if not key:
        return None
    return (db.query(OrganizationResource)
            .filter(OrganizationResource.provider == "agentmail", OrganizationResource.kind == "inbox",
                    or_(OrganizationResource.external_id == key, OrganizationResource.name == key)).first())


def _suppress_undeliverable(db: Session, inbox: OrganizationResource, type_: str, data: dict) -> dict:
    """A hard bounce or a complaint puts the recipient on the suppression list of the sender's client
    (the workspace-wide list when the mailbox has none), so the next send to them is refused before any
    money moves. A soft bounce (a full mailbox, a server that is down) suppresses nobody. Never raises:
    the event is recorded either way."""
    from . import clients, tables
    client = ""

    def out(suppressed: list) -> dict:
        return {**({"client": client} if client else {}), "suppressed": suppressed}

    try:
        client = clients.of_resource(db, inbox)
        if type_ == "email.bounced" and bounces.is_soft_bounce(data):
            return out([])
        people = [a for a in data.get("recipients") or [] if isinstance(a, str) and "@" in a][:50]
        if not people:
            return out([])
        done = tables.suppress(db, inbox.organization_id, people,
                              reason="bounce" if type_ == "email.bounced" else "complaint",
                              note=f"automatic: {type_} on {inbox.name}", client=client)
        return out([a["value"] for a in done["added"]])
    except Exception:
        log.exception("automatic suppression failed inbox=%s", inbox.name)
        db.rollback()
        return out([])


def ingest_agentmail(db: Session, body: dict) -> WorkspaceEvent | None:
    known = AGENTMAIL_EVENTS.get(str(body.get("event_type") or ""))
    if known is None:
        return None
    type_, key = known
    obj = body.get(key) if isinstance(body.get(key), dict) else {}
    row = _inbox_row(db, obj.get("inbox_id"))
    if row is None:
        return None
    data = {"inbox": row.name, "inbox_id": row.external_id, "message_id": obj.get("message_id") or "",
            "thread_id": obj.get("thread_id") or ""}
    if type_ == "email.received":
        data.update({"from": obj.get("from") or obj.get("from_") or "", "to": obj.get("to") or [],
                     "cc": obj.get("cc") or [], "subject": obj.get("subject") or "",
                     "preview": str(obj.get("preview") or obj.get("text") or "")[:500],
                     "labels": [str(x) for x in obj.get("labels") or []],
                     "received_at": obj.get("timestamp") or ""})
        data.update(read_body(obj.get("text"), obj.get("html"), MAX_TEXT))
        data["preview"] = data["preview"] or data["text"][:200]
        if bounces.is_auto_reply(data["from"], data["subject"], data["text"] or data["preview"]):
            data["auto_reply"] = True
    else:
        data.update({"recipients": _addresses(obj.get("recipients")), "at": obj.get("timestamp") or ""})
        if type_ in ("email.bounced", "email.complained"):
            data.update({"type": obj.get("type") or "", "sub_type": obj.get("sub_type") or ""})
            data.update(_suppress_undeliverable(db, row, type_, data))
        if type_ == "email.rejected":
            data["reason"] = obj.get("reason") or ""
    return record(db, row.organization_id, type_, "agentmail", str(body.get("event_id") or "") or None, data)



def unipile_auth() -> str:
    """The Unipile-Auth value our webhooks are registered with: derived, so
    it needs no secret of its own."""
    return hmac.new(get_settings().api_key_hash_secret.encode(), b"unipile-events", hashlib.sha256).hexdigest()


def _account_row(db: Session, account_id) -> OrganizationResource | None:
    from .adapters.unipile import KINDS

    if not account_id:
        return None
    return (db.query(OrganizationResource)
            .filter(OrganizationResource.provider == "unipile", OrganizationResource.kind.in_(KINDS),
                    OrganizationResource.external_id == str(account_id)).first())


def ingest_unipile(db: Session, body: dict) -> WorkspaceEvent | None:
    status = body.get("AccountStatus")
    if isinstance(status, dict):
        row = _account_row(db, status.get("account_id"))
        state = str(status.get("message") or "").upper()
        if row is None or (state not in DISCONNECTED and state != "RECONNECTED"):
            return None
        network = row.kind.split("_", 1)[0]
        data = {"network": network, "account": row.name, "account_id": row.external_id, "status": state}
        if state in DISCONNECTED:
            data["next_step"] = f"Run {network}.account with name \"{row.name}\" for a reconnect link."
        return record(db, row.organization_id,
                      "account.disconnected" if state in DISCONNECTED else "account.reconnected", "unipile", None, data)
    row = _account_row(db, body.get("account_id"))
    if row is None:
        return None
    network, kind = row.kind.split("_", 1)[0], str(body.get("event") or "")
    base = {"account": row.name, "account_id": row.external_id}
    if kind == "new_relation" and network == "linkedin":
        who = str(body.get("user_provider_id") or "")
        return record(db, row.organization_id, "linkedin.new_connection", "unipile",
                      f"relation:{row.external_id}:{who}" if who else None,
                      {**base, "name": body.get("user_full_name") or "", "provider_id": who,
                       "public_identifier": body.get("user_public_identifier") or "",
                       "profile_url": body.get("user_profile_url") or ""})
    if kind == "mail_received" and network == "gmail":
        email_id = str(body.get("email_id") or "")
        return record(db, row.organization_id, "gmail.received", "unipile", f"mail:{email_id}" if email_id else None,
                      {**base, "message_id": email_id, "provider_id": body.get("provider_id") or "",
                       "thread_id": body.get("thread_id") or "", "from": body.get("from_attendee") or {},
                       "to": body.get("to_attendees") or [], "cc": body.get("cc_attendees") or [],
                       "subject": body.get("subject") or "", "text": _text(body.get("body_plain")),
                       "sent_at": body.get("date") or "", "has_attachments": bool(body.get("has_attachments"))})
    if kind == "message_received" and network in ("linkedin", "instagram", "whatsapp"):
        sender = body.get("sender") if isinstance(body.get("sender"), dict) else {}
        info = body.get("account_info") if isinstance(body.get("account_info"), dict) else {}
        if body.get("is_sender") or (info.get("user_id") and info.get("user_id") == sender.get("attendee_provider_id")):
            return None
        message_id = str(body.get("message_id") or "")
        return record(db, row.organization_id, f"{network}.message_received", "unipile",
                      f"message:{message_id}" if message_id else None,
                      {**base, "chat_id": body.get("chat_id") or "", "message_id": message_id,
                       "text": _text(body.get("message")), "sender_id": sender.get("attendee_provider_id") or "",
                       "sender_name": sender.get("attendee_name") or "",
                       "sender_profile_url": sender.get("attendee_profile_url") or "",
                       "sent_at": body.get("timestamp") or ""})
    return None



def send(method: str, url: str, **kw) -> httpx.Response:
    """All provider HTTP goes through here so tests can replace it."""
    return httpx.request(method, url, timeout=30, **kw)


def _json(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _remember(db: Session, provider: str, source: str, external_id: str, url: str, secret: str | None) -> None:
    row = db.query(ProviderWebhook).filter_by(provider=provider, source=source).first()
    if row is None:
        db.add(ProviderWebhook(provider=provider, source=source, external_id=external_id, url=url, secret=secret))
    else:
        row.external_id, row.url, row.secret = external_id, url, secret
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def ensure_sources(db: Session) -> list[str]:
    """Register this server's inbound URLs at each configured provider, once.
    Idempotent: a source already recorded for the current URL is skipped, an
    existing provider-side webhook is adopted instead of duplicated. Returns
    what it registered."""
    settings = get_settings()
    base = settings.public_api_url.rstrip("/")
    if not base.startswith("https://"):
        return []
    done = []
    have = {(r.provider, r.source): r for r in db.query(ProviderWebhook).all()}

    if settings.agentmail_api_key:
        url = f"{base}/v1/inbound/agentmail"
        row = have.get(("agentmail", "events"))
        if row is None or row.url != url or not row.secret:
            from .adapters.agentmail import API_BASE
            r = send("POST", f"{API_BASE}/webhooks",
                     headers={"Authorization": f"Bearer {settings.agentmail_api_key}", "Content-Type": "application/json"},
                     json={"url": url, "event_types": list(AGENTMAIL_EVENTS),
                           "client_id": "rg-events-" + hashlib.sha256(url.encode()).hexdigest()[:12]})
            body = _json(r)
            if r.status_code < 300 and body.get("webhook_id") and body.get("secret"):
                _remember(db, "agentmail", "events", str(body["webhook_id"]), url, str(body["secret"]))
                done.append("agentmail:events")
            else:
                log.warning("AgentMail webhook registration answered %s", r.status_code)

    from . import dmarc
    if dmarc.enabled() and dmarc.receiving_key():
        url = f"{base}/v1/inbound/resend"
        row = have.get(("resend", "receiving"))
        if row is None or row.url != url or not row.secret:
            headers = {"Authorization": f"Bearer {dmarc.receiving_key()}", "Content-Type": "application/json"}
            listed = _json(send("GET", f"{dmarc.RESEND_API}/webhooks", headers=headers))
            hook = next((w for w in listed.get("data") or [] if isinstance(w, dict) and w.get("endpoint") == url), None)
            adopted = hook is not None
            if hook is not None and not hook.get("signing_secret") and hook.get("id"):
                hook = _json(send("GET", f"{dmarc.RESEND_API}/webhooks/{hook['id']}", headers=headers)) or hook
            if hook is None:
                r = send("POST", f"{dmarc.RESEND_API}/webhooks", headers=headers,
                         json={"endpoint": url, "events": ["email.received"]})
                hook = _json(r) if r.status_code < 300 else None
                if hook is None:
                    log.warning("Resend webhook registration answered %s", r.status_code)
            if hook and hook.get("id") and hook.get("signing_secret"):
                _remember(db, "resend", "receiving", str(hook["id"]), url, str(hook["signing_secret"]))
                done.append("resend:receiving" + (" (adopted)" if adopted else ""))

    if settings.unipile_dsn and settings.unipile_api_key:
        url = f"{base}/v1/inbound/unipile"
        api = settings.unipile_dsn.rstrip("/") + "/api/v1"
        headers = {"X-API-KEY": settings.unipile_api_key, "Accept": "application/json"}
        missing = [s for s in UNIPILE_SOURCES if (have.get(("unipile", s)) is None or have[("unipile", s)].url != url)]
        existing = {}
        if missing:
            listed = _json(send("GET", f"{api}/webhooks", headers=headers, params={"limit": 250}))
            existing = {str(w.get("name")): w for w in listed.get("items") or []
                        if isinstance(w, dict) and w.get("request_url") == url}
        for source in missing:
            name = f"rg-events-{source}"
            if name in existing and existing[name].get("id"):
                _remember(db, "unipile", source, str(existing[name]["id"]), url, None)
                done.append(f"unipile:{source} (adopted)")
                continue
            spec = {"source": source, "request_url": url, "name": name, "format": "json",
                    "headers": [{"key": "Content-Type", "value": "application/json"},
                                {"key": "Unipile-Auth", "value": unipile_auth()}]}
            r = send("POST", f"{api}/webhooks", headers=headers, json={**spec, "events": UNIPILE_SOURCES[source]})
            if 400 <= r.status_code < 500:
                r = send("POST", f"{api}/webhooks", headers=headers, json=spec)
            body = _json(r)
            if r.status_code < 300 and body.get("webhook_id"):
                _remember(db, "unipile", source, str(body["webhook_id"]), url, None)
                done.append(f"unipile:{source}")
            else:
                log.warning("Unipile %s webhook registration answered %s", source, r.status_code)
    return done
