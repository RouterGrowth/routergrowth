"""Outbound guard: the checks every send passes before any money moves."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from . import clients, history, tables
from .errors import err
from .models import (ApiRun, DataRow, OrganizationMembership, OrganizationResource, OutboundGuard, RowIdentity,
                     Touch, User)

DEFAULT_REPEAT_DAYS = 30
MAX_REPEAT_DAYS = 365
BLOCKING = ("suppressed", "repeat_touch", "opted_out")


def channel(capability: str | None) -> str | None:
    return history.TOUCH_CHANNELS.get(capability or "")


def recipients(capability: str, payload: dict) -> tuple[list[tuple[str, str]], bool]:
    """(identities of the people a send reaches, whether it replies in an existing thread)."""
    p = payload if isinstance(payload, dict) else {}
    out: list[tuple[str, str]] = []

    def add(kind: str, value: str | None) -> None:
        if value and (kind, value) not in out:
            out.append((kind, value))

    in_thread = False
    if capability in history.EMAIL_SENDS:
        for f in ("to", "cc", "bcc"):
            vals = p.get(f)
            for v in ([vals] if isinstance(vals, str) else vals if isinstance(vals, list) else []):
                add("email", tables.norm_email(v))
        in_thread = bool(p.get("in_reply_to"))
    elif capability in ("linkedin.invite", "linkedin.message"):
        add("linkedin", tables.norm_linkedin(p.get("profile_url")))
        if p.get("provider_id") not in (None, ""):
            add("linkedin_id", str(p["provider_id"]).strip())
        add("email", tables.norm_email(p.get("email")))
        in_thread = capability == "linkedin.message" and bool(p.get("chat_id"))
    elif capability == "instagram.message":
        found = tables.handle_from_url(p.get("profile_url"))
        if found:
            add("handle", f"{found[0]}:{found[1]}")
        if (h := tables._norm_handle(p.get("handle"))):
            add("handle", f"instagram:{h}")
        if p.get("messaging_id") not in (None, ""):
            add("instagram_id", str(p["messaging_id"]).strip())
        in_thread = bool(p.get("chat_id"))
    elif capability == "whatsapp.message":
        add("phone", tables.norm_phone(p.get("phone")))
        in_thread = bool(p.get("chat_id"))
    return out, in_thread


def repeat_days(db: Session, org_id: str) -> int:
    row = db.query(OutboundGuard).filter_by(organization_id=org_id).first()
    return DEFAULT_REPEAT_DAYS if row is None else int(row.repeat_touch_days)


def set_repeat_days(db: Session, org_id: str, days) -> dict:
    try:
        days = int(days)
    except (TypeError, ValueError):
        raise err("invalid_request", "repeat_touch_days is a whole number of days (0 turns the guard off).")
    if not 0 <= days <= MAX_REPEAT_DAYS:
        raise err("invalid_request", f"repeat_touch_days is between 0 (off) and {MAX_REPEAT_DAYS}.")
    row = db.query(OutboundGuard).filter_by(organization_id=org_id).first()
    if row is None:
        row = OutboundGuard(organization_id=org_id, repeat_touch_days=days)
        db.add(row)
    else:
        row.repeat_touch_days = days
    db.commit()
    return status(db, org_id)


def status(db: Session, org_id: str) -> dict:
    days = repeat_days(db, org_id)
    return {"repeat_touch_days": days, "enabled": days > 0,
            "note": ("A new conversation with someone already contacted on the same channel in the last "
                     f"{days} days is blocked; replies in a thread and your own addresses pass."
                     if days else "Off: repeat first touches are not checked. Suppressions always are.")}


def _own_addresses(db: Session, org_id: str) -> set[str]:
    emails = {e.lower() for (e,) in db.query(User.email).join(
        OrganizationMembership, OrganizationMembership.user_id == User.id)
        .filter(OrganizationMembership.organization_id == org_id)}
    for (name,) in db.query(OrganizationResource.name).filter(
            OrganizationResource.organization_id == org_id,
            OrganizationResource.kind.in_(("inbox", "gmail_account"))):
        if isinstance(name, str) and "@" in name:
            emails.add(name.lower())
    return emails


def _who(ident: tuple[str, str]) -> str:
    kind, value = ident
    return f"linkedin.com/{value}" if kind == "linkedin" else value


def check(db: Session, org_id: str, environment: str, capability: str | None, payload: dict,
          routing_opts: dict | None, linked_row: DataRow | None = None) -> None:
    """Raise `suppressed` or `repeat_touch` for a send that must not go out."""
    ch = channel(capability)
    if ch is None:
        return
    idents, in_thread = recipients(capability, payload)
    if linked_row is not None:
        idents += [(k, v) for k, v in tables.identities(linked_row.data or {}) if k not in tables.LOOKUP_ONLY]
    if not idents:
        return
    expanded = tables.expand(db, org_id, idents)
    client = clients.of_sender(db, org_id, capability, payload)
    hits = tables.suppression_hits(db, org_id, expanded, client)
    if hits:
        s = hits[0]
        whose = f"the suppression list of client {s.client}" if s.client else "this workspace's suppression list"
        raise err("suppressed",
                  f"{_who((s.kind, s.value))} is on {whose} ({s.reason}, since "
                  f"{tables._iso(s.created_at)[:10]}), so nothing was sent or charged. Remove the suppression "
                  f"(table_write unsuppress) only if the person asked to hear from you again.",
                  {"control": "suppression_list", "kind": s.kind, "value": s.value, "reason": s.reason,
                   "client": s.client or None})
    if in_thread or (routing_opts or {}).get("allow_repeat"):
        return
    own_days = clients.repeat_days(db, org_id, client)
    days = repeat_days(db, org_id) if own_days is None else own_days
    if days <= 0:
        return
    own = _own_addresses(db, org_id)
    people = [(k, v) for k, v in expanded if k != "domain" and not (k == "email" and v in own)]
    if not people:
        return
    since = datetime.now(timezone.utc) - timedelta(days=days)
    wanted = set(people)
    prior = None
    for chunk in tables._chunks(list({v for _, v in wanted})):
        for t in (db.query(Touch).filter(Touch.organization_id == org_id, Touch.environment == environment,
                                         Touch.channel == ch, Touch.created_at >= since, Touch.value.in_(chunk),
                                         clients.only(Touch.client, client))
                  .order_by(Touch.created_at.desc())):
            if (t.kind, t.value) in wanted and (prior is None or tables._aware(t.created_at) > tables._aware(prior.created_at)):
                prior = t
    if prior is not None:
        raise err("repeat_touch",
                  f"{_who((prior.kind, prior.value))} already got a {ch.replace('_', ' ')} from "
                  f"{'client ' + client if client else 'this workspace'} on "
                  f"{tables._iso(prior.created_at)[:10]} (run {prior.run_id}), so this new conversation was not "
                  f"sent and nothing was charged. Reply in that thread (in_reply_to or chat_id), or pass "
                  f"allow_repeat=true only with the user's say-so. The window is {days} days "
                  f"(/v1/outbound-guard).",
                  {"control": "repeat_touch_guard", "kind": prior.kind, "value": prior.value,
                   "run_id": prior.run_id, "window_days": days, "client": client or None})


def record(db: Session, run: ApiRun) -> None:
    """After a successful send: index its recipients and stamp their rows."""
    ch = channel(run.capability)
    if ch is None or run.status != "succeeded":
        return
    idents, in_thread = recipients(run.capability, run.input or {})
    link = (run.routing_opts or {}).get("record")
    linked = None
    if isinstance(link, dict) and isinstance(link.get("table"), str):
        t = tables.get_table(db, run.organization_id, link["table"], missing_ok=True)
        linked = tables.find_row(db, t, link.get("key")) if t is not None else None
    if not idents and linked is not None:
        idents = [(k, v) for k, v in tables.identities(linked.data or {}) if k not in tables.LOOKUP_ONLY][:1]
    now = datetime.now(timezone.utc)
    client = run.client or ""
    for kind, value in idents:
        db.add(Touch(organization_id=run.organization_id, run_id=run.id, environment=run.environment or "live",
                     capability=run.capability, channel=ch, kind=kind, value=value[:500], in_thread=in_thread,
                     client=client, created_at=now))
    row_ids = set()
    if linked is not None:
        row_ids.add(linked.id)
    wanted = set(idents)
    for chunk in tables._chunks(list({v for _, v in wanted})):
        for kind, value, rid in (db.query(RowIdentity.kind, RowIdentity.value, RowIdentity.row_id)
                                 .filter(RowIdentity.organization_id == run.organization_id,
                                         RowIdentity.value.in_(chunk))):
            if (kind, value) in wanted:
                row_ids.add(rid)
    for chunk in tables._chunks(list(row_ids)):
        for row in db.query(DataRow).filter(DataRow.id.in_(chunk)):
            row.last_touch_at, row.last_touch_channel = now, ch
            row.touches = (row.touches or 0) + 1
            row.last_run_id = run.id
    db.commit()


def last_touches(db: Session, org_id: str, idents, limit: int = 10) -> list[dict]:
    """The most recent touches on any of these identities, newest first."""
    wanted = set(idents)
    if not wanted:
        return []
    out = []
    for chunk in tables._chunks(list({v for _, v in wanted})):
        for t in (db.query(Touch).filter(Touch.organization_id == org_id, Touch.value.in_(chunk))
                  .order_by(Touch.created_at.desc()).limit(200)):
            if (t.kind, t.value) in wanted:
                out.append(t)
    out.sort(key=lambda t: tables._aware(t.created_at), reverse=True)
    return [{"run_id": t.run_id, "capability": t.capability, "channel": t.channel, "environment": t.environment,
             "to": _who((t.kind, t.value)), "in_thread": t.in_thread, "client": t.client or None,
             "created_at": tables._iso(t.created_at)}
            for t in out[:limit]]


def backfill(db: Session, *, org_id: str | None = None, apply: bool = False) -> dict[str, int]:
    """Index the recipients of successful sends made before the workspace's
    touches were recorded (before 2026-11-23 they were recorded only for
    workspaces that had turned tables on). One workspace, or every workspace
    with a successful send. Idempotent: runs already indexed are skipped.
    Returns touches per workspace."""
    orgs = [org_id] if org_id else [o for (o,) in db.query(ApiRun.organization_id).filter(
        ApiRun.status == "succeeded", ApiRun.capability.in_(list(history.TOUCH_CHANNELS))).distinct()]
    per_org: dict[str, int] = {}
    for org in orgs:
        done = {rid for (rid,) in db.query(Touch.run_id).filter(Touch.organization_id == org).distinct()}
        runs = (db.query(ApiRun)
                .filter(ApiRun.organization_id == org, ApiRun.status == "succeeded",
                        ApiRun.capability.in_(list(history.TOUCH_CHANNELS)))
                .order_by(ApiRun.created_at.desc()).limit(10_000))
        n = 0
        for run in runs:
            if run.id in done:
                continue
            idents, in_thread = recipients(run.capability, run.input or {})
            for kind, value in idents:
                n += 1
                if apply:
                    db.add(Touch(organization_id=org, run_id=run.id, environment=run.environment or "live",
                                 capability=run.capability, channel=history.TOUCH_CHANNELS[run.capability],
                                 kind=kind, value=value[:500], in_thread=in_thread, client=run.client or "",
                                 created_at=run.finished_at or run.created_at))
        if apply:
            db.commit()
        if n:
            per_org[org] = n
    return per_org
