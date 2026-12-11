"""Webhook endpoints: a workspace registers a URL and every event it
subscribed to (app/events.py) is POSTed there, signed."""

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy.orm import Session

from .config import get_settings
from .errors import err
from .models import WebhookDelivery, WebhookEndpoint, WorkspaceEvent

log = logging.getLogger("routergrowth.webhooks")

MAX_ENDPOINTS = 5
TIMEOUT_S = 10
BACKOFF = [60, 300, 1800, 7200, 21600, 86400]
DISABLE_AFTER = timedelta(days=3)
STUCK_AFTER = timedelta(minutes=5)
SWEEP_EVERY_S = 30
SWEEP_BATCH = 100

_pool: ThreadPoolExecutor | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z") if dt else None



def _resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def check_url(url: str, strict: bool | None = None) -> str:
    """The URL if a delivery may go there. Strict (production) means https and
    public addresses only; elsewhere http://localhost works for development."""
    if strict is None:
        strict = get_settings().app_env == "production"
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http") or not host or parts.username or parts.password or len(url) > 2000:
        raise err("invalid_request", "url must be an https URL without credentials in it.")
    if not strict:
        return parts.geturl()
    if parts.scheme != "https":
        raise err("invalid_request", "url must use https.")
    if host == "routergrowth.com" or host.endswith(".routergrowth.com"):
        raise err("invalid_request", "url must be a server of yours, not RouterGrowth's.")
    try:
        addresses = [ipaddress.ip_address(a.split("%", 1)[0]) for a in _resolve(host)]
    except (OSError, ValueError):
        raise err("invalid_request", f"url host {host} does not resolve.")
    if not addresses or any(not a.is_global for a in addresses):
        raise err("invalid_request", "url must resolve to a public address.")
    return parts.geturl()



def endpoint_payload(e: WebhookEndpoint, *, secret: bool = False) -> dict:
    out = {"webhook_id": e.id, "url": e.url, "description": e.description or "", "events": list(e.events or []),
           "enabled": bool(e.enabled), "disabled_reason": e.disabled_reason or "",
           "failing_since": _iso(e.failing_since), "last_delivery_at": _iso(e.last_delivery_at),
           "last_status_code": e.last_status_code, "created_at": _iso(e.created_at)}
    if secret:
        out["secret"] = e.secret
    return out


def delivery_payload(d: WebhookDelivery) -> dict:
    return {"delivery_id": d.id, "event_id": d.event_id, "event_type": d.event_type, "status": d.status,
            "attempts": d.attempts, "status_code": d.last_status_code, "error": d.last_error or "",
            "next_attempt_at": _iso(d.next_attempt_at) if d.status == "pending" else None,
            "delivered_at": _iso(d.delivered_at), "created_at": _iso(d.created_at)}


def create(db: Session, organization_id: str, url: str, events=None, description: str | None = None) -> WebhookEndpoint:
    from .events import parse_types

    if db.query(WebhookEndpoint).filter_by(organization_id=organization_id).count() >= MAX_ENDPOINTS:
        raise err("conflict", f"A workspace has at most {MAX_ENDPOINTS} webhook endpoints. Delete one first.")
    e = WebhookEndpoint(organization_id=organization_id, url=check_url(url), events=parse_types(events),
                        description=(description or "").strip()[:200] or None,
                        secret="whsec_" + secrets.token_urlsafe(32))
    db.add(e)
    db.commit()
    return e


def update(db: Session, e: WebhookEndpoint, *, url=None, events=None, description=None, enabled=None) -> WebhookEndpoint:
    from .events import parse_types

    if url is not None:
        e.url = check_url(url)
    if events is not None:
        e.events = parse_types(events)
    if description is not None:
        e.description = description.strip()[:200] or None
    if enabled is not None:
        e.enabled = bool(enabled)
        if e.enabled:
            e.disabled_reason, e.failing_since = None, None
        else:
            e.disabled_reason = "Switched off by the workspace."
    db.commit()
    return e



def sign(secret: str, timestamp: int, body: bytes) -> str:
    return hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()


def send(url: str, body: bytes, headers: dict) -> int:
    """The POST itself, here so tests can replace it. Returns the status code."""
    return httpx.post(url, content=body, headers=headers, timeout=TIMEOUT_S, follow_redirects=False).status_code


def post(endpoint: WebhookEndpoint, event: dict, delivery_id: str = "") -> tuple[int | None, str]:
    """One signed POST of an event body. (status code, error); the error is
    empty on a 2xx."""
    body = json.dumps(event, separators=(",", ":")).encode()
    stamp = int(time.time())
    headers = {"Content-Type": "application/json", "User-Agent": "RouterGrowth-Webhooks/1",
               "RouterGrowth-Signature": f"t={stamp},v1={sign(endpoint.secret, stamp, body)}",
               "RouterGrowth-Event-Id": str(event.get("id") or ""),
               "RouterGrowth-Event-Type": str(event.get("type") or "")}
    if delivery_id:
        headers["RouterGrowth-Delivery-Id"] = delivery_id
    try:
        code = send(check_url(endpoint.url), body, headers)
    except httpx.TimeoutException:
        return None, f"no answer within {TIMEOUT_S} seconds"
    except httpx.HTTPError as exc:
        return None, f"could not connect: {type(exc).__name__}"
    except Exception as exc:
        return None, str(getattr(exc, "message", "") or type(exc).__name__)[:200]
    return code, "" if 200 <= code < 300 else f"answered {code}"


def enqueue(db: Session, event: WorkspaceEvent) -> list[str]:
    """A pending delivery per enabled endpoint subscribed to the event's
    type. The caller commits, then kicks the returned ids."""
    ids = []
    for e in db.query(WebhookEndpoint).filter_by(organization_id=event.organization_id, enabled=True).all():
        if e.events and event.type not in e.events:
            continue
        d = WebhookDelivery(organization_id=event.organization_id, endpoint_id=e.id, event_id=event.id,
                            event_type=event.type, next_attempt_at=_now())
        db.add(d)
        db.flush()
        ids.append(d.id)
    return ids


def _submit(fn, *args) -> None:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webhook")
    _pool.submit(fn, *args)


def kick(delivery_ids: list[str]) -> None:
    """First attempts, off the request thread: the provider that pushed the
    event gets its 200 without waiting on the workspace's server."""
    for delivery_id in delivery_ids:
        _submit(_attempt_job, delivery_id)


def _attempt_job(delivery_id: str) -> None:
    from .db import SessionLocal

    db = SessionLocal()
    try:
        attempt(db, delivery_id)
    except Exception:
        log.exception("webhook delivery %s failed unexpectedly", delivery_id)
        db.rollback()
    finally:
        db.close()


def attempt(db: Session, delivery_id: str) -> str | None:
    """Claim one pending delivery and send it. Returns its status after the
    attempt, or None when another worker holds it."""
    from .events import payload

    now = _now()
    claimed = (db.query(WebhookDelivery)
               .filter(WebhookDelivery.id == delivery_id, WebhookDelivery.status == "pending")
               .update({"status": "sending", "claimed_at": now}, synchronize_session=False))
    db.commit()
    if not claimed:
        return None
    d = db.get(WebhookDelivery, delivery_id)
    db.refresh(d)
    endpoint, event = db.get(WebhookEndpoint, d.endpoint_id), db.get(WorkspaceEvent, d.event_id)
    if endpoint is None or event is None or not endpoint.enabled:
        d.status, d.next_attempt_at = "failed", None
        d.last_error = "the endpoint was deleted or switched off" if event is not None else "the event is no longer kept"
        db.commit()
        return d.status
    code, error = post(endpoint, payload(event), d.id)
    now = _now()
    d.attempts += 1
    d.last_status_code, d.last_error = code, error or None
    endpoint.last_delivery_at, endpoint.last_status_code = now, code
    if not error:
        d.status, d.delivered_at, d.next_attempt_at = "delivered", now, None
        endpoint.failing_since = None
    else:
        if endpoint.failing_since is None:
            endpoint.failing_since = now
        elif now - _aware(endpoint.failing_since) >= DISABLE_AFTER:
            endpoint.enabled = False
            endpoint.disabled_reason = (f"Switched off after failing every delivery since {_iso(endpoint.failing_since)} "
                                        f"(last: {error}). Fix the endpoint, then PATCH enabled to true.")
        if d.attempts > len(BACKOFF) or not endpoint.enabled:
            d.status, d.next_attempt_at = "failed", None
        else:
            d.status, d.next_attempt_at = "pending", now + timedelta(seconds=BACKOFF[d.attempts - 1])
    db.commit()
    return d.status


def sweep(db: Session) -> int:
    """Send every delivery that is due, and take back claims whose process
    died mid-attempt. Returns how many attempts ran."""
    now = _now()
    (db.query(WebhookDelivery)
     .filter(WebhookDelivery.status == "sending", WebhookDelivery.claimed_at < now - STUCK_AFTER)
     .update({"status": "pending", "next_attempt_at": now}, synchronize_session=False))
    db.commit()
    due = [row.id for row in db.query(WebhookDelivery.id)
           .filter(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
           .order_by(WebhookDelivery.next_attempt_at).limit(SWEEP_BATCH).all()]
    return sum(1 for delivery_id in due if attempt(db, delivery_id) is not None)


def test(endpoint: WebhookEndpoint) -> dict:
    """Send a webhook.test event now, once, outside the event stream."""
    event = {"id": "evt_test_" + secrets.token_hex(8), "type": "webhook.test", "created_at": _iso(_now()),
             "data": {"message": "A test event from RouterGrowth. Real events carry the same envelope."}}
    code, error = post(endpoint, event)
    return {"delivered": not error, "status_code": code, "error": error, "event": event}
