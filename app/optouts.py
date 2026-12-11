"""Privacy opt-outs: people who asked RouterGrowth itself to stop looking them
up and to stop delivering messages to them."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, time, timedelta, timezone

from fastapi import Request
from sqlalchemy import String, cast, func, or_
from sqlalchemy.orm import Session, undefer

from . import emailer, tables
from .config import get_settings
from .errors import ApiError, err
from .models import ApiRun, DataRow, DataTable, OptOut, OptOutRequest, RowIdentity
from .ratelimit import client_ip
from .security import hash_api_key

log = logging.getLogger(__name__)

KINDS = ("email", "linkedin", "phone", "handle")
SUBJECT_CAPS = {"contact.find", "contact.verify", "contact.phone", "contact.decision_maker", "person.enrich", "social.profile",
                "linkedin.profile", "instagram.profile", "whatsapp.profile"}
LIST_CAPS = {"people.search", "linkedin.search"}
LOOKUP_CAPS = SUBJECT_CAPS | LIST_CAPS
REDACTED = {"redacted": "privacy_opt_out"}
LINK_HOURS = 24
MAX_IDENTIFIERS = 10
MIN_FILL_MS = 1500
REQUESTS_PER_IP_PER_DAY = 10
REQUESTS_PER_EMAIL_PER_DAY = 3
ACCEPTED = {"status": "sent",
            "message": f"Check your inbox: we sent a link to confirm the opt-out. It works for {LINK_HOURS} hours."}
LOOKUP_NOTE = ("This person has opted out of lookups through RouterGrowth (routergrowth.com/privacy), so no "
               "result is returned and nothing was charged.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)



def parse(text) -> tuple[str, str] | None:
    """One identifier as a person types it: an email, a LinkedIn profile URL,
    a social profile URL or a phone number."""
    if not isinstance(text, str) or not text.strip():
        return None
    text = text.strip()
    if (email := tables.norm_email(text)):
        return "email", email
    if (li := tables.norm_linkedin(text)):
        return "linkedin", li
    if (found := tables.handle_from_url(text)):
        return "handle", f"{found[0]}:{found[1]}"
    if all(ch.isdigit() or ch in "+-(). " for ch in text) and (phone := tables.norm_phone(text)):
        return "phone", phone
    return None


def display(kind: str, value: str) -> str:
    if kind == "linkedin":
        return f"linkedin.com/{value}"
    if kind == "phone":
        return f"+{value}"
    return value


def _person(data) -> list[tuple[str, str]]:
    return [i for i in tables.identities(data) if i[0] in KINDS] if isinstance(data, dict) else []


def input_identities(capability: str, payload: dict) -> list[tuple[str, str]]:
    out = _person(payload)
    handle = tables._norm_handle((payload or {}).get("handle"))
    if handle and capability.startswith("instagram."):
        out.append(("handle", f"instagram:{handle}"))
    return out


def hits(db: Session, idents) -> list[OptOut]:
    wanted = {(k, v) for k, v in idents if k in KINDS}
    if not wanted:
        return []
    found = []
    for chunk in tables._chunks(list({v for _, v in wanted})):
        found += [o for o in db.query(OptOut).filter(OptOut.value.in_(chunk)) if (o.kind, o.value) in wanted]
    return found


def _any_opt_outs(db: Session) -> bool:
    return db.query(OptOut.id).first() is not None


def _walk_idents(obj, out: set) -> None:
    if isinstance(obj, dict):
        out.update(_person(obj))
        for v in obj.values():
            _walk_idents(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _walk_idents(v, out)



def lookup_refused(db: Session, capability: str, payload: dict) -> bool:
    """True when a lookup's input names an opted-out person: run nothing."""
    return capability in SUBJECT_CAPS and bool(hits(db, input_identities(capability, payload or {})))


def answer_refused(db: Session, capability: str, result) -> bool:
    """True when a one-person lookup answered with an opted-out person."""
    if capability not in SUBJECT_CAPS or not isinstance(result, dict) or not _any_opt_outs(db):
        return False
    found: set = set()
    _walk_idents(result, found)
    return bool(hits(db, found))


def scrub_list(db: Session, capability: str, result):
    """Drop opted-out people from a people list. Returns (result, how many)."""
    if capability not in LIST_CAPS or not isinstance(result, dict) or not _any_opt_outs(db):
        return result, 0
    found: set = set()
    _walk_idents(result, found)
    wanted = {(o.kind, o.value) for o in hits(db, found)}
    if not wanted:
        return result, 0
    out, removed = {}, 0
    for k, v in result.items():
        if isinstance(v, list):
            kept = [item for item in v if not (isinstance(item, dict) and set(_person(item)) & wanted)]
            removed += len(v) - len(kept)
            v = kept
        out[k] = v
    if removed:
        out["opted_out_removed"] = removed
    return out, removed


def check_send(db: Session, capability: str | None, payload: dict, org_id: str | None = None) -> None:
    """Raise opted_out for a message to someone who opted out with RouterGrowth.
    With org_id (a workspace with tables), the workspace's rows widen the
    recipient to every identity they tie to them, as for suppressions."""
    from . import sendguard

    if sendguard.channel(capability) is None or not _any_opt_outs(db):
        return
    idents, _ = sendguard.recipients(capability, payload)
    if org_id is not None and idents:
        idents = list(tables.expand(db, org_id, idents))
    found = hits(db, idents)
    if found:
        o = found[0]
        raise err("opted_out",
                  f"{display(o.kind, o.value)} has opted out of messages sent through RouterGrowth "
                  f"(routergrowth.com/privacy), so nothing was sent or charged. This applies to every workspace "
                  f"and cannot be lifted from one.",
                  {"control": "privacy_opt_out", "kind": o.kind})



def add(db: Session, idents, *, source: str, requested_by: str | None = None, request_id: str | None = None,
        note: str | None = None) -> list[tuple[str, str]]:
    """Record opt-outs; returns the ones that were new. Idempotent."""
    have = {(o.kind, o.value) for o in hits(db, idents)}
    new = []
    for kind, value in idents:
        if kind in KINDS and (kind, value) not in have and (kind, value) not in new:
            db.add(OptOut(kind=kind, value=value[:500], source=source, requested_by=requested_by,
                          request_id=request_id, note=note))
            new.append((kind, value))
    db.commit()
    return new


def remove(db: Session, idents) -> int:
    """Operator only: undo an opt-out recorded by mistake."""
    n = 0
    for o in hits(db, idents):
        db.delete(o)
        n += 1
    db.commit()
    return n



def _needle(kind: str, value: str) -> str:
    """A lowercase substring every stored copy of this identity contains."""
    if kind == "linkedin":
        return value.lower()
    if kind == "handle":
        return value.split(":", 1)[1].lower()
    if kind == "phone":
        return value[-4:]
    return value.lower()


def _scrub(obj, wanted: set, found: list):
    """obj with every person who carries a wanted identity taken out: list
    items dropped, a nested person replaced by REDACTED. found collects them."""
    if isinstance(obj, dict):
        if set(_person(obj)) & wanted:
            found.append(obj)
            return dict(REDACTED)
        return {k: _scrub(v, wanted, found) for k, v in obj.items()}
    if isinstance(obj, list):
        out = []
        for item in obj:
            if isinstance(item, dict) and set(_person(item)) & wanted:
                found.append(item)
                continue
            out.append(_scrub(item, wanted, found))
        return out
    return obj


def purge(db: Session, idents, *, apply: bool = False) -> dict:
    """Every table row and lookup result in any workspace that carries one of
    these identities. apply=False reports (an access request: the records
    themselves are in `records`); apply=True deletes the rows and redacts the
    runs."""
    wanted = {(k, v) for k, v in idents if k in KINDS}
    report = {"rows": 0, "runs": 0, "workspaces": [], "records": []}
    if not wanted:
        return report
    orgs: set[str] = set()

    row_ids: dict[str, str] = {}
    for chunk in tables._chunks(list({v for _, v in wanted})):
        for kind, value, row_id, org in (db.query(RowIdentity.kind, RowIdentity.value, RowIdentity.row_id,
                                                  RowIdentity.organization_id)
                                         .filter(RowIdentity.value.in_(chunk))):
            if (kind, value) in wanted:
                row_ids[row_id] = org
    rows = []
    for chunk in tables._chunks(list(row_ids)):
        rows += db.query(DataRow).filter(DataRow.id.in_(chunk)).all()
    for row in rows:
        orgs.add(row.organization_id)
        report["records"].append({"type": "table_row", "workspace": row.organization_id,
                                  "table_id": row.table_id, "key": row.key, "data": row.data})
    report["rows"] = len(rows)

    needles = {_needle(k, v) for k, v in wanted}
    runs: dict[str, ApiRun] = {}
    for needle in needles:
        q = (db.query(ApiRun).options(undefer(ApiRun.result))
             .filter(ApiRun.capability.in_(sorted(LOOKUP_CAPS)),
                     or_(func.lower(cast(ApiRun.input, String)).like(f"%{needle}%"),
                         func.lower(cast(ApiRun.result, String)).like(f"%{needle}%"))))
        for run in q.limit(5000):
            runs[run.id] = run
    redacted = []
    for run in runs.values():
        found: list = []
        new_result = _scrub(run.result, wanted, found) if run.result is not None else None
        input_hit = bool(set(input_identities(run.capability or "", run.input or {})) & wanted)
        if not found and not input_hit:
            continue
        orgs.add(run.organization_id)
        report["records"].append({"type": "run", "workspace": run.organization_id, "run_id": run.id,
                                  "capability": run.capability, "created_at": tables._iso(run.created_at),
                                  "data": found or [run.input]})
        redacted.append((run, new_result, input_hit or run.capability in SUBJECT_CAPS))
    report["runs"] = len(redacted)
    report["workspaces"] = sorted(orgs)

    if apply:
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.table_id] = counts.get(row.table_id, 0) + 1
        for chunk in tables._chunks([r.id for r in rows]):
            db.query(RowIdentity).filter(RowIdentity.row_id.in_(chunk)).delete(synchronize_session=False)
            db.query(DataRow).filter(DataRow.id.in_(chunk)).delete(synchronize_session=False)
        for table_id, n in counts.items():
            t = db.get(DataTable, table_id)
            if t is not None:
                t.row_count = max(0, (t.row_count or 0) - n)
        for run, new_result, whole in redacted:
            run.result = dict(REDACTED) if whole and run.capability in SUBJECT_CAPS else new_result
            if whole:
                run.input = dict(REDACTED)
        db.commit()
    return report



def _midnight() -> datetime:
    return datetime.combine(_now().date(), time.min, tzinfo=timezone.utc)


def _link(token: str) -> str:
    return f"{get_settings().public_web_url.rstrip('/')}/privacy/opt-out?t={token}"


def submit(db: Session, request: Request, email: str, others: list[str] | None = None,
           honeypot: str = "", elapsed_ms: int | None = None) -> dict:
    if (honeypot or "").strip() or (elapsed_ms is not None and elapsed_ms < MIN_FILL_MS):
        return dict(ACCEPTED)
    address = tables.norm_email(email or "")
    if address is None:
        raise err("invalid_request", "Enter the email address you want to opt out.")
    others = [o for o in (others or []) if isinstance(o, str) and o.strip()]
    if len(others) > MAX_IDENTIFIERS:
        raise err("invalid_request", f"Add at most {MAX_IDENTIFIERS} other identifiers, or write to hello@routergrowth.com.")
    idents = [("email", address)]
    unknown = []
    for raw in others:
        parsed = parse(raw)
        if parsed is None:
            unknown.append(raw.strip()[:100])
        elif parsed not in idents:
            idents.append(parsed)
    if unknown:
        raise err("invalid_request", "These are not an email, a LinkedIn or social profile URL, or a phone number: "
                  + ", ".join(unknown), {"invalid": unknown})

    ip = client_ip(request)
    if db.query(OptOutRequest).filter(OptOutRequest.client_ip == ip, OptOutRequest.created_at >= _midnight()).count() \
            >= REQUESTS_PER_IP_PER_DAY:
        raise ApiError("rate_limited", "This network has sent many opt-out requests today. Try again tomorrow, "
                                       "or write to hello@routergrowth.com.", 429)
    if db.query(OptOutRequest).filter(OptOutRequest.email == address, OptOutRequest.created_at >= _midnight()).count() \
            >= REQUESTS_PER_EMAIL_PER_DAY:
        return dict(ACCEPTED)

    token = secrets.token_urlsafe(32)
    row = OptOutRequest(email=address, identifiers=[list(i) for i in idents], token_hash=hash_api_key(token),
                        client_ip=ip)
    db.add(row)
    db.commit()
    settings = get_settings()
    out = dict(ACCEPTED)
    if settings.resend_api_key:
        try:
            emailer.send_opt_out_link(address, [display(k, v) for k, v in idents], _link(token), LINK_HOURS)
        except ApiError:
            db.delete(row)
            db.commit()
            raise
    elif settings.app_env == "production":
        db.delete(row)
        db.commit()
        raise err("email_not_configured", "Opt-out emails are unavailable right now. Write to hello@routergrowth.com.")
    else:
        out["dev_link"] = _link(token)
    return out


def _by_token(db: Session, token: str) -> OptOutRequest:
    row = db.query(OptOutRequest).filter_by(token_hash=hash_api_key(token or "")).first()
    if row is None:
        raise ApiError("not_found", "This link is not valid. Request a new one on routergrowth.com/privacy/opt-out.", 404)
    return row


def view(row: OptOutRequest) -> dict:
    return {"status": row.status, "email": row.email,
            "identifiers": [display(k, v) for k, v in (row.identifiers or [])],
            "removed": {k: (row.removed or {}).get(k, 0) for k in ("rows", "runs")} if row.status == "done" else None,
            "confirmed_at": tables._iso(row.confirmed_at)}


def preview(db: Session, token: str) -> dict:
    return view(_by_token(db, token))


def confirm(db: Session, token: str) -> dict:
    row = _by_token(db, token)
    if row.status == "done":
        return view(row)
    if _now() - _aware(row.created_at) > timedelta(hours=LINK_HOURS):
        raise ApiError("link_expired", "This link has expired. Request a new one on routergrowth.com/privacy/opt-out.", 410)
    claimed = db.query(OptOutRequest).filter(OptOutRequest.id == row.id, OptOutRequest.status == "pending").update(
        {"status": "done", "confirmed_at": _now()}, synchronize_session=False)
    db.commit()
    db.refresh(row)
    if claimed != 1:
        return view(row)
    idents = [tuple(i) for i in row.identifiers or []]
    add(db, idents, source="request", requested_by=row.email, request_id=row.id)
    try:
        report = purge(db, idents, apply=True)
        row.removed = {"rows": report["rows"], "runs": report["runs"], "workspaces": len(report["workspaces"])}
    except Exception:
        log.exception("opt-out purge failed request=%s", row.id)
        db.rollback()
        row = db.get(OptOutRequest, row.id)
        row.removed = {"rows": 0, "runs": 0, "error": "purge pending"}
    db.commit()
    _notify_operator(row)
    return view(row)


def _notify_operator(row: OptOutRequest) -> None:
    """The operator forwards each opt-out to the providers that hold their own copies."""
    if not get_settings().resend_api_key:
        return
    lines = "\n".join(f"- {display(k, v)}" for k, v in (row.identifiers or []))
    text = (f"A privacy opt-out was confirmed ({row.id}).\n\n{lines}\n\n"
            f"Removed: {row.removed}\n\n"
            "Lookups and sends for these identifiers are now blocked in every workspace. Forward the request to "
            "the contact data providers (LeadMagic, Apollo, Icypeas, Findymail) within 30 days, as the privacy "
            "policy promises. Rerun the purge with: python -m app.ops.optouts purge --apply "
            + " ".join(display(k, v) for k, v in (row.identifiers or [])))
    for to in {e.strip().lower() for e in get_settings().admin_emails.split(",") if e.strip()}:
        try:
            emailer.send_operator_notice(to, "Privacy opt-out confirmed", text)
        except ApiError:
            log.warning("opt-out notice to %s failed", to)
