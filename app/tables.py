"""Workspace tables: the lists a workspace keeps between sessions."""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import Float, and_, case, cast, func, not_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session, undefer

from . import access, billing, history, watch as watch_mod
from .errors import ApiError, err
from .models import (ApiRun, DataRow, DataTable, Organization, OrganizationMembership, RowIdentity, Suppression,
                     User)

log = logging.getLogger("routergrowth.tables")


MAX_ROW_BYTES = 16_384
MAX_WRITE_ROWS = 500
DEFAULT_PAGE = 50
MAX_PAGE = 500
MAX_ROWS_PER_TABLE = 50_000
MAX_COLUMNS_SEEN = 200
MAX_CSV_BYTES = 1_000_000
SIGNALS_KEPT = 5
QUOTAS: dict[str | None, tuple[int, int]] = {
    None: (25_000, 20), "starter": (50_000, 50), "plus": (100_000, 100), "pro": (500_000, 100), "scale": (2_000_000, 500)}

KEY_KINDS = ("auto", "domain", "email", "linkedin", "phone", "handle")
PERSON_ORDER = ("email", "linkedin", "phone", "handle")
LOOKUP_ONLY = ("company", "name_domain")
SUPPRESSIBLE = ("email", "domain", "linkedin", "phone", "handle")
REASONS = ("unsubscribe", "bounce", "complaint", "not_interested", "manual")
ROW_SYSTEM = ("status", "next_at")
ROW_OUTPUT_KEYS = {"row_id", "key", "status", "next_at", "touches", "last_touch_at", "last_touch_channel",
                   "suppressed", "data", "created_at", "updated_at", "saved", "table"}
SYSTEM_COLUMNS = ("status", "next_at", "touches", "last_touch_at", "last_touch_channel", "created_at",
                  "updated_at", "key")
DATE_COLUMNS = ("next_at", "last_touch_at", "created_at", "updated_at")
OPS = ("eq", "ne", "in", "nin", "exists", "empty", "contains", "gt", "gte", "lt", "lte")
FIELD_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")

_UNSET = object()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def _iso(dt: datetime | None) -> str | None:
    return _aware(dt).isoformat() if dt is not None else None


def _empty(v) -> bool:
    return v is None or v == "" or v == [] or v == {}


def _chunks(items: list, n: int = 500):
    for i in range(0, len(items), n):
        yield items[i:i + n]



PLATFORM_HOSTS = {"instagram.com": "instagram", "tiktok.com": "tiktok", "x.com": "x", "twitter.com": "x",
                  "youtube.com": "youtube", "youtu.be": "youtube", "reddit.com": "reddit",
                  "facebook.com": "facebook", "fb.com": "facebook", "threads.net": "threads",
                  "threads.com": "threads", "github.com": "github", "bsky.app": "bluesky",
                  "linkedin.com": "linkedin"}
PLATFORM_ALIASES = {"twitter": "x", "ig": "instagram", "insta": "instagram", "fb": "facebook", "yt": "youtube"}
PLATFORMS = set(PLATFORM_HOSTS.values())
NOT_ACCOUNTS = {"p", "reel", "reels", "tv", "stories", "explore", "hashtag", "tag", "status", "i", "watch",
                "search", "share", "shorts", "video", "home", "intent", "r", "groups", "events", "pages",
                "hashtags", "login", "about", "privacy"}
SPECIFIC_HANDLE_FIELDS = {"instagram": "instagram", "instagram_handle": "instagram", "tiktok": "tiktok",
                          "tiktok_handle": "tiktok", "x_handle": "x", "twitter": "x", "twitter_handle": "x",
                          "youtube": "youtube", "youtube_handle": "youtube"}
GENERIC_HANDLE_FIELDS = ("handle", "author_handle", "username")
HANDLE_RE = re.compile(r"^[a-z0-9._-]{1,100}$")
EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[a-z]{2,}$")


def slug(name) -> str:
    """The table name as stored: lowercase letters, digits and dashes."""
    if not isinstance(name, str):
        raise err("invalid_request", "Name the table, e.g. skincare-creators-fr.")
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:63].rstrip("-")
    if not s:
        raise err("invalid_request", "Name the table with letters or digits, e.g. skincare-creators-fr.")
    return s


def platform_of(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    p = value.strip().lower()
    p = PLATFORM_ALIASES.get(p, p)
    return p if p in PLATFORMS else None


def _platform_of_host(host: str) -> str | None:
    for h, p in PLATFORM_HOSTS.items():
        if host == h or host.endswith("." + h):
            return p
    return None


def _norm_handle(value) -> str | None:
    if not isinstance(value, str):
        return None
    h = value.strip().lstrip("@").lower()
    return h if HANDLE_RE.match(h) else None


def handle_from_url(value) -> tuple[str, str] | None:
    """(platform, handle) for a social profile URL; None for posts, LinkedIn and other hosts."""
    if not isinstance(value, str) or "/" not in value:
        return None
    hp = history._host_and_path(value)
    if not hp:
        return None
    platform = _platform_of_host(hp[0])
    if not platform or platform == "linkedin":
        return None
    segs = [s for s in hp[1].split("/") if s]
    if not segs:
        return None
    first = segs[0].lower()
    if platform == "reddit" and first in ("user", "u") and len(segs) > 1:
        first = segs[1]
    elif platform == "youtube" and first in ("c", "user", "channel") and len(segs) > 1:
        first = segs[1]
    elif first.lstrip("@") in NOT_ACCOUNTS:
        return None
    h = _norm_handle(first)
    return (platform, h) if h else None


def norm_email(value) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    m = re.search(r"<([^>]+)>", v)
    if m:
        v = m.group(1)
    v = v.strip().lower()
    if v.startswith("mailto:"):
        v = v[len("mailto:"):]
    return v if EMAIL_RE.match(v) else None


def norm_linkedin(value) -> str | None:
    """in/<slug> for a LinkedIn member URL."""
    if not isinstance(value, str):
        return None
    v = history.normalize(value, "linkedin")
    return v if v and v.startswith("in/") else None


def norm_phone(value) -> str | None:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    digits = re.sub(r"\D", "", value)
    return digits if 7 <= len(digits) <= 15 else None


def norm_domain(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return history.normalize(value, "domain")


def _name_domain(first, last, name, domain) -> str | None:
    """'jane doe@acme.com': how contact.find names its subject."""
    if not domain:
        return None
    if isinstance(first, str) and isinstance(last, str) and first.strip() and last.strip():
        full = f"{first} {last}"
    elif isinstance(name, str) and len(name.split()) >= 2:
        full = name
    else:
        return None
    full = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", full)).strip().casefold()
    return f"{full}@{domain}"


def identities(data: dict, key_kind: str = "auto") -> list[tuple[str, str]]:
    """Every (kind, value) the row carries, strongest first. Top-level fields only."""
    out: list[tuple[str, str]] = []

    def add(kind: str, value: str | None) -> None:
        if value and (kind, value) not in out:
            out.append((kind, value[:500]))

    if not isinstance(data, dict):
        return out
    platform = platform_of(data.get("platform"))
    add("email", norm_email(data.get("email")))
    for f in ("linkedin_url", "linkedin", "profile_url", "author_url"):
        add("linkedin", norm_linkedin(data.get(f)))
    if platform == "linkedin":
        for f in GENERIC_HANDLE_FIELDS:
            h = _norm_handle(data.get(f))
            if h:
                add("linkedin", f"in/{h}")
    add("phone", norm_phone(data.get("phone")))
    for f, plat in SPECIFIC_HANDLE_FIELDS.items():
        v = data.get(f)
        found = handle_from_url(v)
        if found:
            add("handle", f"{found[0]}:{found[1]}")
        elif (h := _norm_handle(v)):
            add("handle", f"{plat}:{h}")
    for f in ("profile_url", "author_url"):
        found = handle_from_url(data.get(f))
        if found:
            add("handle", f"{found[0]}:{found[1]}")
    if platform and platform != "linkedin":
        for f in GENERIC_HANDLE_FIELDS:
            h = _norm_handle(data.get(f))
            if h:
                add("handle", f"{platform}:{h}")
    pid = data.get("provider_id")
    if pid not in (None, "") and (platform == "linkedin"
                                  or (platform is None and any(k == "linkedin" for k, _ in out))):
        add("linkedin_id", str(pid).strip())
    mid = data.get("messaging_id")
    if mid not in (None, ""):
        add("instagram_id", str(mid).strip())
    domain = next((d for d in (norm_domain(data.get(f)) for f in ("domain", "website", "company_domain")) if d), None)
    if key_kind == "domain":
        add("domain", domain)
    else:
        add("company", domain)
        add("name_domain", _name_domain(data.get("first_name"), data.get("last_name"), data.get("name"), domain))
    return out


def _mergeable(idents) -> list[tuple[str, str]]:
    return [i for i in idents if i[0] not in LOOKUP_ONLY]


def pick_key(idents, key_kind: str, data: dict) -> str | None:
    if key_kind.startswith("field:"):
        v = data.get(key_kind[len("field:"):])
        if _empty(v) or isinstance(v, (dict, list)):
            return None
        return re.sub(r"\s+", " ", str(v)).strip().casefold()[:500] or None
    order = PERSON_ORDER if key_kind == "auto" else (key_kind,)
    for kind in order:
        for k, v in idents:
            if k == kind:
                return v
    return None


def parse_ref(ref, platform: str | None = None) -> list[tuple[str, str]]:
    """What a caller-supplied identifier names: an email, a LinkedIn or social
    profile URL, platform:handle, a phone or a domain."""
    if not isinstance(ref, str) or not ref.strip():
        return []
    s = ref.strip()
    m = re.match(r"^([A-Za-z]+):@?([A-Za-z0-9._-]+)$", s)
    if m and platform_of(m.group(1)):
        p, h = platform_of(m.group(1)), _norm_handle(m.group(2))
        if not h:
            return []
        return [("linkedin", f"in/{h}")] if p == "linkedin" else [("handle", f"{p}:{h}")]
    if (e := norm_email(s)):
        return [("email", e)]
    if (li := norm_linkedin(s)):
        return [("linkedin", li)]
    if (hu := handle_from_url(s)):
        return [("handle", f"{hu[0]}:{hu[1]}")]
    if s.startswith("@"):
        p, h = platform_of(platform), _norm_handle(s)
        if p and h:
            return [("linkedin", f"in/{h}")] if p == "linkedin" else [("handle", f"{p}:{h}")]
        return []
    kind = history.detect_kind(s)
    if kind == "phone" and (ph := norm_phone(s)):
        return [("phone", ph)]
    if kind in ("domain", "url") and (d := norm_domain(s)):
        return [("domain", d)]
    return []



REL_RE = re.compile(r"^([+-])\s*(\d{1,4})\s*([mhdw])$")


def parse_time(value, field: str = "next_at") -> datetime | None:
    """ISO 8601, or relative to now: +4d, +12h, -7d, +2w, +30m, or 'now'."""
    if value is None or value == "":
        return None
    if isinstance(value, str):
        v = value.strip().lower()
        if v == "now":
            return _now()
        m = REL_RE.match(v)
        if m:
            n = int(m.group(2))
            delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n),
                     "d": timedelta(days=n), "w": timedelta(weeks=n)}[m.group(3)]
            return _now() + delta if m.group(1) == "+" else _now() - delta
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            pass
        else:
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    raise err("invalid_request", f"{field} takes an ISO 8601 time (2026-10-01T09:00:00Z) or a relative "
                                 f"one: +4d, +12h, -7d, now.")



def _plan(db: Session, org_id: str) -> str | None:
    if billing.unlimited(org_id):
        return "scale"
    org = db.get(Organization, org_id)
    if org is None or not org.plan or org.plan_until is None:
        return None
    return org.plan if _aware(org.plan_until) > _now() else None


def quota(db: Session, org_id: str) -> dict:
    plan = _plan(db, org_id)
    max_rows, max_tables = QUOTAS.get(plan, QUOTAS[None])
    used_rows = db.query(func.coalesce(func.sum(DataTable.row_count), 0)).filter(
        DataTable.organization_id == org_id).scalar() or 0
    used_tables = db.query(func.count(DataTable.id)).filter(DataTable.organization_id == org_id).scalar() or 0
    return {"plan": plan or "pay_per_call", "rows": int(used_rows), "max_rows": max_rows,
            "tables": int(used_tables), "max_tables": max_tables, "max_rows_per_table": MAX_ROWS_PER_TABLE}


def _key_kind(value) -> str:
    if value is None or value == "":
        return "auto"
    if not isinstance(value, str):
        raise err("invalid_request", "key must be a string.")
    v = value.strip()
    if v.lower() in KEY_KINDS:
        return v.lower()
    if v.lower().startswith("field:") and FIELD_RE.match(v[len("field:"):]):
        return "field:" + v[len("field:"):]
    raise err("invalid_request", "key is one of auto (a person: email, then LinkedIn, phone, handle), domain "
                                 "(companies), email, linkedin, phone, handle, or field:<name> for your own "
                                 "unique column.")


def _columns_arg(columns) -> list | None:
    if columns is None:
        return None
    if not isinstance(columns, list) or len(columns) > MAX_COLUMNS_SEEN:
        raise err("invalid_request", f"columns is a list of up to {MAX_COLUMNS_SEEN} entries.")
    out = []
    for c in columns:
        if isinstance(c, str):
            c = {"name": c}
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not FIELD_RE.match(c["name"]):
            raise err("invalid_request", "Each column is a name, or {name, type, description}.")
        out.append({k: str(v)[:300] for k, v in c.items() if k in ("name", "type", "description")})
    return out


def get_table(db: Session, org_id: str, name, *, missing_ok: bool = False) -> DataTable | None:
    t = db.query(DataTable).filter_by(organization_id=org_id, name=slug(name)).first()
    if t is None and not missing_ok:
        raise err("not_found", f"No table '{slug(name)}' in this workspace. The tables tool (GET /v1/tables) "
                               f"lists them; the first write to a new name creates it.")
    if t is not None:
        access.require_list(db, t)
    return t


def create_table(db: Session, org_id: str, name, *, title=None, description=None, key=None,
                 columns=None) -> DataTable:
    name = slug(name)
    if db.query(DataTable).filter_by(organization_id=org_id, name=name).first() is not None:
        raise err("conflict", f"Table '{name}' already exists.")
    q = quota(db, org_id)
    if q["tables"] >= q["max_tables"]:
        raise err("payload_too_large",
                  f"This workspace holds {q['tables']} tables, the most its plan ({q['plan']}) allows. "
                  f"Drop one you no longer need, or move to a monthly plan for more.")
    t = DataTable(organization_id=org_id, name=name,
                  title=(str(title).strip()[:200] or None) if title else None,
                  description=(str(description).strip()[:1000] or None) if description else None,
                  key_kind=_key_kind(key), columns=_columns_arg(columns), columns_seen=[], row_count=0,
                  owner_user_id=access.actor(db))
    db.add(t)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise err("conflict", f"Table '{name}' already exists.")
    return t


def _guess_key(rows: list) -> str:
    sample = []
    for r in rows[:50]:
        try:
            sample.append(_row_input(r)[0])
        except ValueError:
            continue
    if any(any(k in PERSON_ORDER for k, _ in identities(d)) for d in sample):
        return "auto"
    if any(any(k == "domain" for k, _ in identities(d, "domain")) for d in sample):
        return "domain"
    return "auto"


def ensure_table(db: Session, org_id: str, name, *, rows_hint: list | None = None, title=None,
                 description=None, key=None, columns=None) -> tuple[DataTable, bool]:
    """The table, created on first write. Returns (table, created)."""
    t = get_table(db, org_id, name, missing_ok=True)
    if t is not None:
        return t, False
    try:
        return create_table(db, org_id, name, title=title, description=description,
                            key=key or _guess_key(rows_hint or []), columns=columns), True
    except ApiError as e:
        if e.code != "conflict":
            raise
        return get_table(db, org_id, name), False


def update_table(db: Session, org_id: str, name, *, title=_UNSET, description=_UNSET, columns=_UNSET,
                 rename=None) -> DataTable:
    t = get_table(db, org_id, name)
    if title is not _UNSET:
        t.title = (str(title).strip()[:200] or None) if title else None
    if description is not _UNSET:
        t.description = (str(description).strip()[:1000] or None) if description else None
    if columns is not _UNSET:
        t.columns = _columns_arg(columns)
    if rename:
        new = slug(rename)
        if new != t.name and db.query(DataTable).filter_by(organization_id=org_id, name=new).first():
            raise err("conflict", f"Table '{new}' already exists.")
        t.name = new
    t.updated_at = _now()
    db.commit()
    return t


def drop_table(db: Session, org_id: str, name, *, confirm: bool = False) -> dict:
    t = get_table(db, org_id, name)
    if confirm is not True:
        raise err("invalid_request", f"Dropping '{t.name}' deletes its {t.row_count} rows for good. "
                                     f"Pass confirm: true once the user has agreed. Suppressions stay.")
    db.query(RowIdentity).filter(RowIdentity.table_id == t.id).delete(synchronize_session=False)
    n = db.query(DataRow).filter(DataRow.table_id == t.id).delete(synchronize_session=False)
    access.forget(db, access.LIST, t.id)
    db.delete(t)
    db.commit()
    return {"dropped": t.name, "rows_deleted": n}


def owner_names(db: Session, user_ids) -> dict[str, str]:
    """user id -> the name a list shows for its owner. People sign in with an
    email and give no name, so it is the part before the @. Someone who left
    the workspace keeps theirs: the list was still theirs."""
    ids = {u for u in user_ids if u}
    if not ids:
        return {}
    return {uid: (email or "").partition("@")[0] or uid
            for uid, email in db.query(User.id, User.email).filter(User.id.in_(ids))}


def table_summary(t: DataTable, by_status: dict | None = None, owners: dict[str, str] | None = None) -> dict:
    """`owners` is owner_names() for a page of tables; one table looks its own up."""
    owner = None
    if t.owner_user_id:
        if owners is None:
            db = object_session(t)
            owners = owner_names(db, [t.owner_user_id]) if db is not None else {}
        owner = {"user_id": t.owner_user_id, "name": owners.get(t.owner_user_id) or t.owner_user_id}
    return {"table": t.name, "title": t.title, "description": t.description, "key": t.key_kind,
            "owner": owner, "rows": t.row_count, "by_status": by_status or {},
            "columns": [c["name"] for c in (t.columns or [])] or list(t.columns_seen or [])[:50],
            "created_at": _iso(t.created_at), "updated_at": _iso(t.updated_at)}


def set_owner(db: Session, org_id: str, name, user_id: str | None, *, by: str | None, admin: bool) -> DataTable:
    """Hand the list to a teammate, or to nobody (user_id None). For the
    workspace's admins and the list's current owner. Owning a list is a name
    on it and the right to hand it on: who may open it stays with access.py."""
    t = get_table(db, org_id, name)
    if not admin and not (by and by == t.owner_user_id):
        raise err("forbidden", f"Only an admin of this workspace or the owner of '{t.name}' can change its owner.")
    if user_id is not None:
        role = db.query(OrganizationMembership.role).filter_by(organization_id=org_id, user_id=user_id).first()
        if role is None:
            raise err("invalid_request", "The new owner must be a member of this workspace (GET /v1/team lists them).")
        allowed = access.holders(db, access.LIST, [t.id]).get(t.id)
        if allowed and role[0] not in access.ADMIN_ROLES and user_id not in allowed:
            raise err("invalid_request", f"'{t.name}' is restricted to chosen people and the new owner is not one of "
                                         "them. An admin adds them first (dashboard, Settings, Team).")
    t.owner_user_id = user_id
    db.commit()
    return t


def list_tables(db: Session, org_id: str) -> dict:
    hidden = access.hidden_lists(db, org_id)
    tables = [t for t in (db.query(DataTable).filter_by(organization_id=org_id)
                          .order_by(DataTable.updated_at.desc()).all()) if t.id not in hidden]
    counts: dict[str, dict] = defaultdict(dict)
    if tables:
        for table_id, status, n in (db.query(DataRow.table_id, DataRow.status, func.count(DataRow.id))
                                    .filter(DataRow.organization_id == org_id)
                                    .group_by(DataRow.table_id, DataRow.status)):
            counts[table_id][status] = n
    hints = ([] if tables else
             ["No tables yet. The first upsert (or a run with `into`) to a new name creates one; name it after "
              "the job, e.g. skincare-creators-fr, and tell the user the name."])
    owners = owner_names(db, [t.owner_user_id for t in tables])
    return {"count": len(tables), "items": [table_summary(t, counts.get(t.id), owners) for t in tables],
            "quota": quota(db, org_id), "hints": hints}


def describe(db: Session, org_id: str, name) -> dict:
    t = get_table(db, org_id, name)
    by_status = dict(db.query(DataRow.status, func.count(DataRow.id))
                     .filter(DataRow.table_id == t.id).group_by(DataRow.status).all())
    due = (db.query(func.count(DataRow.id))
           .filter(DataRow.table_id == t.id, DataRow.next_at.isnot(None), DataRow.next_at <= _now()).scalar())
    recent = (db.query(DataRow).filter(DataRow.table_id == t.id)
              .order_by(DataRow.updated_at.desc(), DataRow.id).limit(200).all())
    fill: dict[str, int] = defaultdict(int)
    for r in recent:
        for k, v in (r.data or {}).items():
            if not _empty(v):
                fill[k] += 1
    names = [c["name"] for c in (t.columns or [])] or list(t.columns_seen or [])
    columns = [{"name": n, "filled": f"{fill.get(n, 0)}/{len(recent)}"} for n in names]
    supp = _suppressed_ids(db, org_id, recent[:20])
    return {**table_summary(t, by_status), "due": due, "columns": columns,
            "sample": [row_out(r, suppressed=r.id in supp) for r in recent[:20]],
            "hints": [f"{due} row(s) have next_at in the past: query with due=true."] if due else []}



def pluck(obj, path: str):
    """A dotted path into nested dicts and lists: profile.followers, signals.0.url."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


def row_out(row: DataRow, *, fields: list | None = None, suppressed: bool | None = None) -> dict:
    data = row.data or {}
    if fields:
        data = {f: v for f in fields if (v := pluck(data, f)) is not None}
    out = {"row_id": row.id, "key": row.key, "status": row.status, "next_at": _iso(row.next_at),
           "touches": row.touches or 0, "last_touch_at": _iso(row.last_touch_at),
           "last_touch_channel": row.last_touch_channel, "data": data, "updated_at": _iso(row.updated_at)}
    if suppressed is not None:
        out["suppressed"] = suppressed
    if row.sources:
        out["saved"] = sorted(row.sources)
    return out


def _dialect(db: Session) -> str:
    return db.get_bind().dialect.name


def _jtext(field: str):
    parts = field.split(".")
    col = DataRow.data[parts[0]] if len(parts) == 1 else DataRow.data[tuple(parts)]
    return col.as_string()


def _jnum(field: str, dialect: str):
    """The field as a number, NULL when it is not one (never a cast error)."""
    t = _jtext(field)
    if dialect == "postgresql":
        return case((t.op("~")(r"^\s*-?[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?\s*$"), cast(t, Float)), else_=None)
    return case((func.typeof(t).in_(("integer", "real")), t),
                (and_(func.typeof(t) == "text", t.op("GLOB")("[0-9]*"), not_(t.op("GLOB")("*[^0-9.]*"))),
                 cast(t, Float)),
                else_=None)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _field_cond(field: str, op: str, v, dialect: str):
    if field in SYSTEM_COLUMNS:
        col = getattr(DataRow, field)
        if field in DATE_COLUMNS and op not in ("exists", "empty"):
            v = [parse_time(x, field) for x in v] if isinstance(v, list) else parse_time(v, field)
        if op == "eq":
            return col.is_(None) if v is None else col == v
        if op == "ne":
            return col.isnot(None) if v is None else or_(col != v, col.is_(None))
        if op in ("in", "nin"):
            if not isinstance(v, list):
                raise err("invalid_request", f"{op} takes a list.")
            return col.in_(v) if op == "in" else or_(col.notin_(v), col.is_(None))
        if op in ("exists", "empty"):
            present = col.isnot(None) if field != "touches" else col > 0
            return present if (op == "exists") == bool(v) else not_(present)
        if op == "contains":
            return func.lower(col).like(f"%{_like(str(v).lower())}%", escape="\\")
        cmp = {"gt": col > v, "gte": col >= v, "lt": col < v, "lte": col <= v}
        return cmp[op]

    text = _jtext(field)
    if op == "eq":
        if v is None:
            return _field_cond(field, "empty", True, dialect)
        if isinstance(v, bool):
            return text == ("true" if v else "false") if dialect == "postgresql" else text == (1 if v else 0)
        if _is_num(v):
            return _jnum(field, dialect) == v
        return text == str(v)
    if op == "ne":
        return or_(not_(_field_cond(field, "eq", v, dialect)), text.is_(None))
    if op in ("in", "nin"):
        if not isinstance(v, list) or not v:
            raise err("invalid_request", f"{op} takes a non-empty list.")
        nums = [x for x in v if _is_num(x)]
        strs = [str(x) for x in v if not _is_num(x) and x is not None]
        parts = []
        if strs:
            parts.append(text.in_(strs))
        if nums:
            parts.append(_jnum(field, dialect).in_(nums))
        cond = or_(*parts)
        return cond if op == "in" else or_(not_(cond), text.is_(None))
    if op == "exists":
        return text.isnot(None) if v else text.is_(None)
    if op == "empty":
        blank = or_(text.is_(None), text.in_(("", "[]", "{}")))
        return blank if v else not_(blank)
    if op == "contains":
        return func.lower(text).like(f"%{_like(str(v).lower())}%", escape="\\")
    target = _jnum(field, dialect) if _is_num(v) else text
    value = v if _is_num(v) else str(v)
    return {"gt": target > value, "gte": target >= value, "lt": target < value, "lte": target <= value}[op]


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _where(where, dialect: str) -> list:
    if where is None:
        return []
    if not isinstance(where, dict):
        raise err("invalid_request", "where is an object: {field: value} or {field: {op: value}}.")
    conds = []
    for field, spec in where.items():
        if not isinstance(field, str) or not FIELD_RE.match(field):
            raise err("invalid_request", f"'{field}' is not a field name: letters, digits, _ . and -.")
        ops = spec if isinstance(spec, dict) and spec else {"eq": spec}
        for op, v in ops.items():
            if op not in OPS:
                raise err("invalid_request", f"Unknown operator '{op}' on {field}. One of: {', '.join(OPS)}.")
            conds.append(_field_cond(field, op, v, dialect))
    return conds


def filtered(db: Session, t: DataTable, *, status=None, where=None, due=None):
    q = db.query(DataRow).filter(DataRow.table_id == t.id)
    if status:
        statuses = [status] if isinstance(status, str) else list(status)
        q = q.filter(DataRow.status.in_([str(s) for s in statuses]))
    if due is True:
        q = q.filter(DataRow.next_at.isnot(None), DataRow.next_at <= _now())
    elif due is False:
        q = q.filter(or_(DataRow.next_at.is_(None), DataRow.next_at > _now()))
    for cond in _where(where, _dialect(db)):
        q = q.filter(cond)
    return q


def _order(q, order: str | None, dialect: str):
    if not order:
        return q.order_by(DataRow.created_at, DataRow.id)
    desc = order.startswith("-")
    field = order.lstrip("-+")
    if field in SYSTEM_COLUMNS:
        col = getattr(DataRow, field)
        return q.order_by((col.desc() if desc else col.asc()).nulls_last(), DataRow.id)
    if not FIELD_RE.match(field):
        raise err("invalid_request", f"Cannot order by '{order}'.")
    num, text = _jnum(field, dialect), _jtext(field)
    if desc:
        return q.order_by(num.desc().nulls_last(), text.desc().nulls_last(), DataRow.id)
    return q.order_by(num.asc().nulls_last(), text.asc().nulls_last(), DataRow.id)


def query_rows(db: Session, org_id: str, name, *, status=None, where=None, due=None, fields=None,
               order=None, limit=None, cursor=None) -> dict:
    t = get_table(db, org_id, name)
    limit = max(1, min(int(limit or DEFAULT_PAGE), MAX_PAGE))
    try:
        offset = max(0, int(cursor or 0))
    except (TypeError, ValueError):
        raise err("invalid_request", "cursor is the next_cursor of the previous page.")
    if fields is not None and (not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)):
        raise err("invalid_request", "fields is a list of data field names.")
    q = filtered(db, t, status=status, where=where, due=due)
    total = q.order_by(None).count()
    rows = _order(q, order, _dialect(db)).offset(offset).limit(limit + 1).all()
    more = len(rows) > limit
    rows = rows[:limit]
    supp = _suppressed_ids(db, org_id, rows)
    return {"table": t.name, "total": total, "count": len(rows),
            "next_cursor": str(offset + limit) if more else None,
            "rows": [row_out(r, fields=fields, suppressed=r.id in supp) for r in rows]}


def find_row(db: Session, t: DataTable, ref) -> DataRow | None:
    """The row a caller names: its key, row_id, or any identity it carries."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    raw = ref.strip()
    if raw.startswith("row_"):
        r = db.get(DataRow, raw)
        if r is not None and r.table_id == t.id:
            return r
    for candidate in dict.fromkeys([raw, raw.casefold()]):
        r = db.query(DataRow).filter_by(table_id=t.id, key=candidate).first()
        if r is not None:
            return r
    for kind, value in parse_ref(raw):
        r = db.query(DataRow).filter_by(table_id=t.id, key=value).first()
        if r is not None:
            return r
        hit = db.query(RowIdentity.row_id).filter_by(table_id=t.id, kind=kind, value=value).first()
        if hit is not None:
            return db.get(DataRow, hit[0])
    return None


def _find_rows(db: Session, t: DataTable, keys) -> tuple[list[DataRow], list[str]]:
    if not isinstance(keys, list) or not 1 <= len(keys) <= MAX_WRITE_ROWS:
        raise err("invalid_request", f"keys holds 1 to {MAX_WRITE_ROWS} row keys.")
    rows, missing, seen = [], [], set()
    for k in keys:
        r = find_row(db, t, k)
        if r is None:
            missing.append(k)
        elif r.id not in seen:
            seen.add(r.id)
            rows.append(r)
    return rows, missing



def _row_input(raw) -> tuple[dict, dict]:
    """(data, system fields) from one incoming row: a plain object, or a row as
    the read tools return it (so a read, edit, write round trip works)."""
    if not isinstance(raw, dict):
        raise ValueError("each row must be an object")
    if isinstance(raw.get("data"), dict) and set(raw) <= ROW_OUTPUT_KEYS:
        return dict(raw["data"]), {k: raw[k] for k in ROW_SYSTEM if k in raw}
    return ({k: v for k, v in raw.items() if k not in ROW_SYSTEM},
            {k: raw[k] for k in ROW_SYSTEM if k in raw})


def _merge_signals(old: list, new: list) -> list:
    seen, out = set(), []
    for s in list(old) + list(new):
        ident = s.get("url") or s.get("id") if isinstance(s, dict) else None
        marker = json.dumps(ident if ident else s, sort_keys=True, default=str)
        if marker in seen:
            continue
        seen.add(marker)
        out.append(s)
    return out[-SIGNALS_KEPT:]


def merge(old: dict, new: dict, mode: str = "merge") -> dict:
    """Shallow merge: incoming values win, empty values never erase."""
    if mode == "replace":
        return {k: v for k, v in new.items() if not _empty(v)}
    out = dict(old or {})
    for k, v in new.items():
        if _empty(v):
            continue
        if k == "signals" and isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = _merge_signals(out[k], v)
        else:
            out[k] = v
    return out


def _status_arg(status) -> str:
    if not isinstance(status, str) or not status.strip() or len(status) > 64:
        raise ValueError("status is a short string, e.g. new, approved, sent_j0")
    return status.strip()


def _no_key_reason(t: DataTable) -> str:
    if t.key_kind == "auto":
        return ("no email, LinkedIn URL, phone or platform handle (instagram:jane, or handle + platform): "
                "this table keys on people")
    if t.key_kind == "domain":
        return "no domain or website: this table keys on companies"
    if t.key_kind.startswith("field:"):
        return f"no value in {t.key_kind[len('field:'):]}: this table keys on it"
    return f"no {t.key_kind}: this table keys on it"


def _reindex(db: Session, t: DataTable, rows: list[DataRow]) -> None:
    ids = [r.id for r in rows]
    for chunk in _chunks(ids):
        db.query(RowIdentity).filter(RowIdentity.row_id.in_(chunk)).delete(synchronize_session=False)
    for r in rows:
        for kind, value in identities(r.data or {}, t.key_kind):
            db.add(RowIdentity(row_id=r.id, table_id=t.id, organization_id=t.organization_id,
                               kind=kind, value=value))


def _seen_columns(seen: list | None, datas) -> list:
    out = list(seen or [])
    have = set(out)
    for d in datas:
        for k in d:
            if k not in have and len(out) < MAX_COLUMNS_SEEN:
                out.append(k)
                have.add(k)
    return out


def upsert(db: Session, org_id: str, name, rows, *, mode: str = "merge", default_status: str | None = None,
           create: dict | None = None, sources: dict | None = None) -> dict:
    """Insert or merge rows by identity. `default_status` applies to new rows
    only; a row's own `status` applies either way. `sources` stamps every row
    written (a run's result landing through `into`)."""
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_WRITE_ROWS:
        raise err("invalid_request", f"rows holds 1 to {MAX_WRITE_ROWS} objects.")
    if mode not in ("merge", "replace"):
        raise err("invalid_request", "mode is merge (default: new values win, empty values never erase) or replace.")
    t, created = ensure_table(db, org_id, name, rows_hint=rows, **(create or {}))
    for attempt in range(2):
        try:
            out = _upsert_once(db, t, rows, mode, default_status, sources)
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            if attempt:
                raise err("conflict", "Another writer was adding the same rows at the same time; retry the call.")
            t = db.get(DataTable, t.id)
    written = out.pop("_idents")
    out["also_in"] = _also_in(db, t, written)
    hints = []
    if out["refused"]:
        hints.append(f"{len(out['refused'])} row(s) refused: see refused[].reason.")
    if out["conflicts"]:
        hints.append(f"{len(out['conflicts'])} row(s) match two existing rows by different identities; "
                     "nothing was written for them. Merge by hand or delete one.")
    for a in out["also_in"]:
        hints.append(f"{a['count']} of these are already in '{a['table']}'"
                     + (f", {a['contacted']} of them contacted" if a["contacted"] else "") + ".")
    return {"table": t.name, "created": created, **out, "hints": hints}


def _upsert_once(db, t: DataTable, rows, mode, default_status, sources) -> dict:
    now = _now()
    prepared, refused = [], []
    for i, raw in enumerate(rows):
        try:
            data, system = _row_input(raw)
            if len(json.dumps(data, default=str)) > MAX_ROW_BYTES:
                raise ValueError(f"over {MAX_ROW_BYTES // 1024} KB of data: keep long text out of rows")
            status = _status_arg(system["status"]) if system.get("status") is not None else None
            next_at = parse_time(system["next_at"]) if "next_at" in system else _UNSET
        except ValueError as e:
            refused.append({"index": i, "reason": str(e)})
            continue
        except ApiError as e:
            refused.append({"index": i, "reason": e.message})
            continue
        ids = identities(data, t.key_kind)
        key = pick_key(ids, t.key_kind, data)
        if not key:
            refused.append({"index": i, "reason": _no_key_reason(t)})
            continue
        prepared.append({"index": i, "data": data, "status": status, "next_at": next_at, "ids": ids, "key": key})

    keys = list({p["key"] for p in prepared})
    values = list({v for p in prepared for _, v in _mergeable(p["ids"])})
    rows_by_id: dict[str, DataRow] = {}
    by_key: dict[str, DataRow] = {}
    for chunk in _chunks(keys):
        for r in db.query(DataRow).filter(DataRow.table_id == t.id, DataRow.key.in_(chunk)):
            by_key[r.key] = r
            rows_by_id[r.id] = r
    id_map: dict[tuple, set] = defaultdict(set)
    for chunk in _chunks(values):
        for rid, kind, value in (db.query(RowIdentity.row_id, RowIdentity.kind, RowIdentity.value)
                                 .filter(RowIdentity.table_id == t.id, RowIdentity.value.in_(chunk))):
            if kind not in LOOKUP_ONLY:
                id_map[(kind, value)].add(rid)
    missing = {rid for s in id_map.values() for rid in s} - set(rows_by_id)
    for chunk in _chunks(list(missing)):
        for r in db.query(DataRow).filter(DataRow.id.in_(chunk)):
            rows_by_id[r.id] = r

    new_rows: list[DataRow] = []
    new_by_ident: dict[tuple, DataRow] = {}
    changed: dict[int, DataRow] = {}
    inserted, updated, unchanged, conflicts = [], [], [], []
    folded = 0
    written_ids = []
    for p in prepared:
        targets = set()
        if p["key"] in by_key:
            targets.add(by_key[p["key"]].id)
        for ident in _mergeable(p["ids"]):
            targets |= id_map.get(ident, set())
        local = next((new_by_ident[i] for i in [("key", p["key"])] + _mergeable(p["ids"]) if i in new_by_ident), None)
        if len(targets) > 1 or (targets and local is not None):
            names = sorted({rows_by_id[r].key for r in targets if r in rows_by_id} | ({local.key} if local else set()))
            conflicts.append({"index": p["index"], "keys": names})
            continue
        if targets:
            row = rows_by_id[next(iter(targets))]
            before = row.data or {}
            merged = merge(before, p["data"], mode)
            did = merged != before
            if p["status"] is not None and p["status"] != row.status:
                row.status, did = p["status"], True
            if p["next_at"] is not _UNSET and _aware(row.next_at) != p["next_at"]:
                row.next_at, did = p["next_at"], True
            if sources:
                row.sources = {**(row.sources or {}), **sources}
            if did:
                row.data, row.updated_at = merged, now
                changed[id(row)] = row
                updated.append(row.key)
            else:
                unchanged.append(row.key)
        elif local is not None:
            local.data = merge(local.data, p["data"], mode)
            if p["status"] is not None:
                local.status = p["status"]
            if p["next_at"] is not _UNSET:
                local.next_at = p["next_at"]
            folded += 1
            row = local
        else:
            born = now + timedelta(microseconds=len(new_rows))
            row = DataRow(table_id=t.id, organization_id=t.organization_id, key=p["key"],
                          data=merge({}, p["data"]), status=p["status"] or default_status or "new",
                          next_at=None if p["next_at"] is _UNSET else p["next_at"],
                          sources=dict(sources or {}), touches=0, created_at=born, updated_at=born)
            new_rows.append(row)
            for ident in [("key", p["key"])] + _mergeable(p["ids"]):
                new_by_ident.setdefault(ident, row)
            inserted.append(row.key)
        written_ids.append(p["ids"])

    if new_rows:
        q = quota(db, t.organization_id)
        if q["rows"] + len(new_rows) > q["max_rows"]:
            raise err("payload_too_large",
                      f"This write adds {len(new_rows)} rows to a workspace holding {q['rows']} of the "
                      f"{q['max_rows']} its plan ({q['plan']}) allows. Delete rows you no longer need, or move "
                      f"to a monthly plan for more.")
        if t.row_count + len(new_rows) > MAX_ROWS_PER_TABLE:
            raise err("payload_too_large", f"A table holds at most {MAX_ROWS_PER_TABLE} rows; '{t.name}' has "
                                           f"{t.row_count}. Split the list into another table.")
        for r in new_rows:
            db.add(r)
    db.flush()
    _reindex(db, t, list(changed.values()) + new_rows)
    t.row_count = (t.row_count or 0) + len(new_rows)
    t.columns_seen = _seen_columns(t.columns_seen, [p["data"] for p in prepared])
    t.updated_at = now
    return {"inserted": len(inserted), "updated": len(updated), "unchanged": len(unchanged),
            "merged_in_call": folded, "conflicts": conflicts, "refused": refused,
            "keys": {"inserted": inserted[:100], "updated": updated[:100]}, "_idents": written_ids}


def _also_in(db: Session, t: DataTable, written: list) -> list[dict]:
    """For rows just written: which other tables of the workspace already hold the same people."""
    by_value: dict[str, set] = defaultdict(set)
    for i, ids in enumerate(written):
        for kind, value in _mergeable(ids):
            by_value[value].add((kind, i))
    if not by_value:
        return []
    hits: dict[str, set] = defaultdict(set)
    rows_hit: dict[str, set] = defaultdict(set)
    for chunk in _chunks(list(by_value)):
        for kind, value, table_id, row_id in (
                db.query(RowIdentity.kind, RowIdentity.value, RowIdentity.table_id, RowIdentity.row_id)
                .filter(RowIdentity.organization_id == t.organization_id, RowIdentity.table_id != t.id,
                        RowIdentity.value.in_(chunk))):
            for k, i in by_value.get(value, ()):
                if k == kind:
                    hits[table_id].add(i)
                    rows_hit[table_id].add(row_id)
    out = []
    hidden = access.hidden_lists(db, t.organization_id)
    for table_id, idx in hits.items():
        other = db.get(DataTable, table_id)
        if other is None or other.id in hidden:
            continue
        by_status: dict[str, int] = defaultdict(int)
        contacted = 0
        for chunk in _chunks(list(rows_hit[table_id])):
            for status, touches in db.query(DataRow.status, DataRow.touches).filter(DataRow.id.in_(chunk)):
                by_status[status] += 1
                contacted += 1 if (touches or 0) > 0 else 0
        out.append({"table": other.name, "count": len(idx), "by_status": dict(by_status), "contacted": contacted})
    return sorted(out, key=lambda a: -a["count"])


def update_rows(db: Session, org_id: str, name, *, keys=None, status=None, where=None, due=None, set_=None,
                if_status=None, limit=None) -> dict:
    """Patch rows by key or by filter. With if_status the status change is a
    compare-and-set: only rows still in that status are changed, so two
    routines claiming the same queue get different rows."""
    t = get_table(db, org_id, name)
    if not isinstance(set_, dict) or not set_:
        raise err("invalid_request", 'Pass set: the fields to change, e.g. {"status": "approved", "next_at": "+4d"}. '
                                     "A null value removes a data field.")
    try:
        new_status = _status_arg(set_["status"]) if set_.get("status") is not None else None
    except ValueError as e:
        raise err("invalid_request", str(e))
    next_at = parse_time(set_["next_at"]) if "next_at" in set_ else _UNSET
    patch = {k: v for k, v in set_.items() if k not in ROW_SYSTEM}
    for k in patch:
        if not FIELD_RE.match(str(k)):
            raise err("invalid_request", f"'{k}' is not a field name.")
    if keys is not None:
        rows, missing = _find_rows(db, t, keys)
    else:
        if limit is None:
            raise err("invalid_request", "An update by filter needs limit (1 to 500).")
        n = max(1, min(int(limit), MAX_WRITE_ROWS))
        rows, missing = (filtered(db, t, status=status, where=where, due=due)
                         .order_by(DataRow.created_at, DataRow.id).limit(n).all()), []
    candidates = len(rows)
    now = _now()
    if if_status is not None:
        allowed = [if_status] if isinstance(if_status, str) else [str(s) for s in if_status]
        won = []
        for r in rows:
            values = {"updated_at": now}
            if new_status:
                values["status"] = new_status
            n = (db.query(DataRow).filter(DataRow.id == r.id, DataRow.status.in_(allowed))
                 .update(values, synchronize_session=False))
            if n == 1:
                won.append(r.id)
        db.commit()
        db.expire_all()
        rows = [db.get(DataRow, rid) for rid in won]
    for r in rows:
        if patch:
            data = dict(r.data or {})
            for k, v in patch.items():
                if v is None:
                    data.pop(k, None)
                else:
                    data[k] = v
            if len(json.dumps(data, default=str)) > MAX_ROW_BYTES:
                db.rollback()
                raise err("payload_too_large", f"Row {r.key} would hold over {MAX_ROW_BYTES // 1024} KB of data.")
            r.data = data
        if new_status and if_status is None:
            r.status = new_status
        if next_at is not _UNSET:
            r.next_at = next_at
        r.updated_at = now
    if patch:
        db.flush()
        _reindex(db, t, rows)
        t.columns_seen = _seen_columns(t.columns_seen, [patch])
    t.updated_at = now
    db.commit()
    supp = _suppressed_ids(db, org_id, rows)
    out = {"table": t.name, "updated": len(rows), "missing": missing,
           "rows": [row_out(r, suppressed=r.id in supp) for r in rows]}
    if if_status is not None:
        out["skipped"] = candidates - len(rows)
    return out


def delete_rows(db: Session, org_id: str, name, *, keys=None, status=None, where=None, due=None,
                limit=None) -> dict:
    t = get_table(db, org_id, name)
    if keys is not None:
        rows, missing = _find_rows(db, t, keys)
    else:
        if limit is None:
            raise err("invalid_request", "A delete by filter needs limit (1 to 500).")
        n = max(1, min(int(limit), MAX_WRITE_ROWS))
        rows, missing = (filtered(db, t, status=status, where=where, due=due)
                         .order_by(DataRow.created_at, DataRow.id).limit(n).all()), []
    ids = [r.id for r in rows]
    for chunk in _chunks(ids):
        db.query(RowIdentity).filter(RowIdentity.row_id.in_(chunk)).delete(synchronize_session=False)
        db.query(DataRow).filter(DataRow.id.in_(chunk)).delete(synchronize_session=False)
    t.row_count = max(0, (t.row_count or 0) - len(ids))
    t.updated_at = _now()
    db.commit()
    return {"table": t.name, "deleted": len(ids), "keys": [r.key for r in rows][:100], "missing": missing}



def expand(db: Session, org_id: str, idents) -> set[tuple[str, str]]:
    """The identities given, plus every identity of the workspace rows that
    carry one of them: an email suppression also covers the same person's
    LinkedIn profile when a row ties the two together."""
    base = {i for i in idents if i[0] not in LOOKUP_ONLY}
    if not base:
        return set()
    row_ids = set()
    for chunk in _chunks(list({v for _, v in base})):
        for kind, value, rid in (db.query(RowIdentity.kind, RowIdentity.value, RowIdentity.row_id)
                                 .filter(RowIdentity.organization_id == org_id, RowIdentity.value.in_(chunk))):
            if (kind, value) in base:
                row_ids.add(rid)
    out = set(base)
    for chunk in _chunks(list(row_ids)):
        for kind, value in db.query(RowIdentity.kind, RowIdentity.value).filter(RowIdentity.row_id.in_(chunk)):
            if kind not in LOOKUP_ONLY:
                out.add((kind, value))
    return out


def suppression_hits(db: Session, org_id: str, idents, client: str | None = None) -> list[Suppression]:
    """Suppressions covering any of these identities (an email is also covered by its domain).
    client None: every list of the workspace (history). A string: what a send from that client is
    held to, its own list plus the workspace-wide one; the empty string is a sender with no client."""
    from . import clients
    wanted = {i for i in idents if i[0] in SUPPRESSIBLE}
    wanted |= {("domain", v.split("@", 1)[1]) for k, v in list(wanted) if k == "email" and "@" in v}
    if not wanted:
        return []
    hits = []
    for chunk in _chunks(list({v for _, v in wanted})):
        q = db.query(Suppression).filter(Suppression.organization_id == org_id, Suppression.value.in_(chunk))
        if client is not None:
            q = q.filter(clients.own_or_shared(Suppression.client, client))
        for s in q:
            if (s.kind, s.value) in wanted:
                hits.append(s)
    hits.sort(key=lambda s: bool(s.client))
    return hits


def _suppressed_ids(db: Session, org_id: str, rows: list[DataRow]) -> set[str]:
    if not rows:
        return set()
    per_row: dict[str, set] = defaultdict(set)
    for chunk in _chunks([r.id for r in rows]):
        for rid, kind, value in (db.query(RowIdentity.row_id, RowIdentity.kind, RowIdentity.value)
                                 .filter(RowIdentity.row_id.in_(chunk))):
            if kind in SUPPRESSIBLE:
                per_row[rid].add((kind, value))
                if kind == "email" and "@" in value:
                    per_row[rid].add(("domain", value.split("@", 1)[1]))
    values = list({v for s in per_row.values() for _, v in s})
    if not values:
        return set()
    hit = set()
    for chunk in _chunks(values):
        hit |= {(k, v) for k, v in db.query(Suppression.kind, Suppression.value)
                .filter(Suppression.organization_id == org_id, Suppression.value.in_(chunk),
                        or_(Suppression.client.is_(None), Suppression.client == ""))}
    return {rid for rid, s in per_row.items() if s & hit}


def suppression_out(s: Suppression) -> dict:
    return {"kind": s.kind, "value": s.value, "reason": s.reason, "note": s.note, "client": s.client or None,
            "source_run_id": s.source_run_id, "created_at": _iso(s.created_at)}


def _subjects_arg(subjects) -> list[str]:
    if isinstance(subjects, str):
        subjects = [subjects]
    if not isinstance(subjects, list) or not 1 <= len(subjects) <= MAX_WRITE_ROWS \
            or not all(isinstance(s, str) for s in subjects):
        raise err("invalid_request", f"subjects holds 1 to {MAX_WRITE_ROWS} identifiers: emails, domains, "
                                     "LinkedIn URLs, phones or platform:handle.")
    return subjects


def suppress(db: Session, org_id: str, subjects, *, reason: str = "manual", note: str | None = None,
             platform: str | None = None, run_id: str | None = None, client: str | None = None) -> dict:
    """client: that client's list (app/clients.py); none: the workspace-wide list, which binds every send."""
    from . import clients
    client = clients.norm(client)
    subjects = _subjects_arg(subjects)
    reason = (reason or "manual").strip().lower()
    if reason not in REASONS:
        raise err("invalid_request", f"reason is one of: {', '.join(REASONS)}.")
    added, already, invalid = [], [], []
    for s in subjects:
        refs = [r for r in parse_ref(s, platform) if r[0] in SUPPRESSIBLE]
        if not refs:
            invalid.append({"subject": s, "reason": "not an email, domain, LinkedIn URL, phone or platform:handle "
                                                    "(a bare @handle needs platform)"})
            continue
        kind, value = refs[0]
        if (db.query(Suppression).filter(Suppression.organization_id == org_id, Suppression.kind == kind,
                                         Suppression.value == value, clients.only(Suppression.client, client))
                .first() is not None):
            already.append({"kind": kind, "value": value})
            continue
        db.add(Suppression(organization_id=org_id, client=client, kind=kind, value=value, reason=reason,
                           note=(str(note)[:300] if note else None), source_run_id=run_id))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            already.append({"kind": kind, "value": value})
            continue
        added.append({"kind": kind, "value": value})
    hints = [(f"Sends from client {client} to these are now blocked; other clients are not affected."
              if client else "Sends to these are now blocked on every channel a table ties them to.")] if added else []
    return {"added": added, "already": already, "invalid": invalid, "client": client or None, "hints": hints}


def unsuppress(db: Session, org_id: str, subjects, *, platform: str | None = None,
               client: str | None = None) -> dict:
    from . import clients
    client = clients.norm(client)
    subjects = _subjects_arg(subjects)
    removed, missing = [], []
    for s in subjects:
        refs = [r for r in parse_ref(s, platform) if r[0] in SUPPRESSIBLE]
        n = 0
        for kind, value in refs[:1]:
            n = (db.query(Suppression).filter(Suppression.organization_id == org_id, Suppression.kind == kind,
                                              Suppression.value == value, clients.only(Suppression.client, client))
                 .delete(synchronize_session=False))
        (removed if n else missing).append(s)
    db.commit()
    return {"removed": removed, "missing": missing}


def list_suppressions(db: Session, org_id: str, *, kind=None, reason=None, limit=None, cursor=None,
                      client: str | None = None) -> dict:
    """client None: every list. A name: that client's list. "none": the workspace-wide list alone."""
    limit = max(1, min(int(limit or DEFAULT_PAGE), MAX_PAGE))
    try:
        offset = max(0, int(cursor or 0))
    except (TypeError, ValueError):
        raise err("invalid_request", "cursor is the next_cursor of the previous page.")
    q = db.query(Suppression).filter(Suppression.organization_id == org_id)
    if client is not None and str(client).strip():
        from . import clients
        q = q.filter(clients.only(Suppression.client, "" if str(client).strip().lower() == "none" else clients.norm(client)))
    if kind:
        q = q.filter(Suppression.kind == kind)
    if reason:
        q = q.filter(Suppression.reason == reason)
    total = q.count()
    rows = q.order_by(Suppression.created_at.desc(), Suppression.id).offset(offset).limit(limit + 1).all()
    more = len(rows) > limit
    return {"total": total, "count": min(len(rows), limit), "next_cursor": str(offset + limit) if more else None,
            "items": [suppression_out(s) for s in rows[:limit]]}



def export_csv(db: Session, org_id: str, name) -> str:
    t = get_table(db, org_id, name)
    cols = [c["name"] for c in (t.columns or [])] or list(t.columns_seen or [])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["key", "status", "next_at", "touches", "last_touch_at"] + cols)
    rows = db.query(DataRow).filter(DataRow.table_id == t.id).order_by(DataRow.created_at, DataRow.id)
    for r in rows.yield_per(500):
        data = r.data or {}
        cells = []
        for c in cols:
            v = data.get(c)
            cells.append("" if v is None else json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
        w.writerow([r.key, r.status, _iso(r.next_at) or "", r.touches or 0, _iso(r.last_touch_at) or ""] + cells)
    return buf.getvalue()


def import_csv(db: Session, org_id: str, name, text: str, *, default_status: str | None = None,
               create: dict | None = None) -> dict:
    if not isinstance(text, str) or not text.strip():
        raise err("invalid_request", "Send the CSV as the request body, first line the column names.")
    if len(text.encode()) > MAX_CSV_BYTES:
        raise err("payload_too_large", f"A CSV import is at most {MAX_CSV_BYTES // 1_000_000} MB; split the file.")
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    rows = []
    for rec in reader:
        row = {}
        for k, v in rec.items():
            if k is None or not str(k).strip() or v in (None, ""):
                continue
            k = str(k).strip()
            if k in ("key", "touches", "last_touch_at"):
                continue
            if isinstance(v, str) and v[:1] in ("[", "{"):
                try:
                    v = json.loads(v)
                except ValueError:
                    pass
            row[k] = v
        if row:
            rows.append(row)
    if not rows:
        raise err("invalid_request", "The CSV has no data rows.")
    total = {"inserted": 0, "updated": 0, "unchanged": 0, "merged_in_call": 0, "conflicts": [], "refused": []}
    table_name, created = None, False
    for start in range(0, len(rows), MAX_WRITE_ROWS):
        res = upsert(db, org_id, name, rows[start:start + MAX_WRITE_ROWS], default_status=default_status,
                     create=create)
        table_name, created = res["table"], created or res["created"]
        for k in ("inserted", "updated", "unchanged", "merged_in_call"):
            total[k] += res[k]
        total["conflicts"] += [{**c, "index": c["index"] + start} for c in res["conflicts"]]
        total["refused"] += [{**c, "index": c["index"] + start} for c in res["refused"]]
    return {"table": table_name, "created": created, "rows_read": len(rows), **total}



def _send_caps() -> set:
    return set(history.TOUCH_CHANNELS)


POST_CAPS = {"social.search", "social.posts", "social.comments"}
SINGLE_INTO_CAPS = {"social.profile"}
INTO_CAPS = set(watch_mod.RECORD_LISTS) | SINGLE_INTO_CAPS
KNOWN_SUBJECT_CAPS = {"contact.find", "contact.phone", "person.enrich", "company.enrich", "company.funding",
                      "company.technologies", "social.profile"}
REUSE_WINDOW = timedelta(days=30)
KNOWN_PREFIX = "known subject: "


def _link_arg(link) -> dict:
    if not isinstance(link, dict) or not isinstance(link.get("table"), str) or not isinstance(link.get("key"), str):
        raise err("invalid_request", 'record is {"table": "...", "key": "<email, URL or row key>", "set": {...}, '
                                     '"save": {...} | "all", "on_miss": {...}}.')
    for f in ("set", "on_miss"):
        if link.get(f) is not None and not isinstance(link[f], dict):
            raise err("invalid_request", f"record.{f} is an object of fields to write.")
    save = link.get("save")
    if save is not None and save not in ("all", True) and not (
            isinstance(save, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in save.items())):
        raise err("invalid_request", 'record.save is "all" or {"<result field>": "<row field>"}.')
    return link


def validate_links(db: Session, org_id: str, capability: str | None, routing_opts: dict | None) -> DataRow | None:
    """Before routing: a record link must name an existing row, an into target
    a capability with a list result. Returns the linked row."""
    opts = routing_opts or {}
    row = None
    if opts.get("record") is not None:
        link = _link_arg(opts["record"])
        t = get_table(db, org_id, link["table"])
        row = find_row(db, t, link["key"])
        if row is None:
            raise err("invalid_request", f"No row '{link['key']}' in table '{t.name}', so nothing was run. "
                                         f"Upsert it first (table_write) or fix the key.")
    into = opts.get("into")
    if into is not None:
        if not isinstance(into, dict) or not isinstance(into.get("table"), str):
            raise err("invalid_request", 'into is {"table": "...", "status": "new", "description": "..."}.')
        slug(into["table"])
        if capability not in INTO_CAPS:
            raise err("invalid_request", f"into takes a list result ({', '.join(sorted(INTO_CAPS))}); for one "
                                         f"result, link a row with record and save.")
        if into.get("status") is not None:
            try:
                _status_arg(into["status"])
            except ValueError as e:
                raise err("invalid_request", str(e))
    return row


def _flat(result: dict) -> dict:
    """A result as row fields: top level, with a nested profile lifted up."""
    out = {}
    for k, v in (result or {}).items():
        if k in ("note", "raw"):
            continue
        if k == "profile" and isinstance(v, dict):
            for pk, pv in v.items():
                out.setdefault(pk, pv)
            continue
        out[k] = v
    return out


def _apply_set(row: DataRow, patch: dict | None, data: dict) -> dict:
    for k, v in (patch or {}).items():
        if k == "status":
            if v is not None:
                row.status = _status_arg(v)
        elif k == "next_at":
            row.next_at = parse_time(v)
        elif v is None:
            data.pop(k, None)
        else:
            data[k] = v
    return data


def apply_record(db: Session, run: ApiRun, link: dict) -> dict:
    t = get_table(db, run.organization_id, link["table"])
    row = find_row(db, t, link["key"])
    if row is None:
        return {"table": t.name, "key": link["key"], "applied": False, "reason": "the row was deleted before the run finished"}
    success = run.status == "succeeded"
    data = dict(row.data or {})
    if success and link.get("save"):
        result = run.result if isinstance(run.result, dict) else {}
        if link["save"] in ("all", True):
            for k, v in _flat(result).items():
                if not _empty(v) and not (isinstance(v, dict) and k in data and not isinstance(data[k], dict)):
                    data[k] = v
        else:
            for src, dst in link["save"].items():
                v = pluck(result, src)
                if not _empty(v):
                    data[dst] = v
    data = _apply_set(row, link.get("set") if success else link.get("on_miss"), data)
    now = _now()
    if success and run.capability and run.capability not in _send_caps():
        row.sources = {**(row.sources or {}), run.capability: {"run_id": run.id, "at": now.isoformat()}}
    row.data, row.last_run_id, row.updated_at = data, run.id, now
    db.flush()
    _reindex(db, t, [row])
    t.columns_seen = _seen_columns(t.columns_seen, [data])
    t.updated_at = now
    db.commit()
    return {"table": t.name, "key": row.key, "applied": True, "status": row.status,
            "next_at": _iso(row.next_at)}


def _authors(run: ApiRun, records: list[dict]) -> list[dict]:
    """Posts and comments turned into the people who wrote them: one row per
    author, their matching posts kept under signals."""
    platform = platform_of((run.input or {}).get("platform"))
    by_author: dict[tuple, dict] = {}
    for r in records:
        author = r.get("author") if isinstance(r.get("author"), str) else None
        explicit = _norm_handle(r.get("author_handle"))
        handle = explicit or (_norm_handle(author) if author and " " not in author.strip() else None)
        p = platform
        found = handle_from_url(r.get("author_url"))
        if found:
            p = p or found[0]
            handle = handle or found[1]
        member = norm_linkedin(r.get("author_url"))
        if member:
            p = p or "linkedin"
        if not p and isinstance(r.get("url"), str):
            hp = history._host_and_path(r["url"])
            p = _platform_of_host(hp[0]) if hp else None
        if p == "linkedin":
            handle = explicit
            ident = member or (f"in/{handle}" if handle else None)
            if not ident:
                continue
            row = by_author.get((p, ident))
            if row is None:
                row = by_author[(p, ident)] = {"platform": p, **({"handle": handle} if handle else {}),
                                               "signals": []}
                if member:
                    row["linkedin_url"] = r["author_url"]
        else:
            if not handle or not p:
                continue
            row = by_author.setdefault((p, handle), {"platform": p, "handle": handle, "signals": []})
        name = r.get("author_name") or (author if author and " " in author.strip() else None)
        if p == "linkedin" and not name and author and author.strip():
            name = author.strip()
        if name and "name" not in row:
            row["name"] = name
        if r.get("author_headline") and "headline" not in row:
            row["headline"] = r["author_headline"]
        if r.get("author_url") and "profile_url" not in row:
            row["profile_url"] = r["author_url"]
        for f in ("author_followers", "followers"):
            if r.get(f) is not None and "followers" not in row:
                row["followers"] = r[f]
        text = r.get("text") or r.get("caption") or r.get("title")
        signal = {"text": text[:280] if isinstance(text, str) else None,
                  "url": r.get("url") or r.get("post_url"),
                  "date": r.get("created_at") or r.get("date") or r.get("timestamp") or r.get("published_at"),
                  "engagement": r.get("engagement")}
        signal = {k: v for k, v in signal.items() if not _empty(v)}
        if signal:
            row["signals"].append(signal)
    rows = []
    for row in by_author.values():
        row["signals"] = row["signals"][-SIGNALS_KEPT:]
        if not row["signals"]:
            del row["signals"]
        rows.append(row)
    return rows


def into_rows(run: ApiRun) -> list[dict]:
    result = run.result if isinstance(run.result, dict) else {}
    if run.capability in SINGLE_INTO_CAPS:
        return [_flat(result)] if result else []
    records = watch_mod.records(run)
    if run.capability in POST_CAPS:
        return _authors(run, records)
    return [dict(r) for r in records]


def _key_for_records(rows: list[dict]) -> str:
    """The key a new table gets from a run's records: people, then companies,
    then the record's own identity (a posting's URL, an award's id)."""
    guess = _guess_key(rows)
    if guess == "domain" or any(any(k in PERSON_ORDER for k, _ in identities(r)) for r in rows[:50]):
        return guess
    field, _ = watch_mod.record_key(rows[0]) if rows else ("hash", "")
    return f"field:{field}" if field != "hash" and FIELD_RE.match(field) else "auto"


def apply_into(db: Session, run: ApiRun, into: dict) -> dict:
    rows = into_rows(run)
    name = slug(into["table"])
    total = {"table": name, "created": False, "records": len(rows), "inserted": 0, "updated": 0, "unchanged": 0,
             "refused": 0, "conflicts": 0, "also_in": []}
    sources = {run.capability: {"run_id": run.id, "at": _now().isoformat()}}
    create = {"description": into.get("description"), "title": into.get("title"),
              "key": into.get("key") or _key_for_records(rows)}
    for chunk in _chunks(rows, MAX_WRITE_ROWS):
        res = upsert(db, run.organization_id, name, chunk, default_status=into.get("status") or "new",
                     create=create, sources=sources)
        total["created"] = total["created"] or res["created"]
        for k in ("inserted", "updated", "unchanged"):
            total[k] += res[k] + (res["merged_in_call"] if k == "unchanged" else 0)
        total["refused"] += len(res["refused"])
        total["conflicts"] += len(res["conflicts"])
        total["also_in"] = res["also_in"] or total["also_in"]
    return total


def after_run(db: Session, run: ApiRun) -> None:
    """Apply a finished run's record link and into target. Never raises: the
    run is settled already, a table problem is reported on the run."""
    opts = run.routing_opts or {}
    if not (opts.get("record") or opts.get("into")) or run.status not in ("succeeded", "no_match"):
        return
    outcome: dict = {}
    try:
        if opts.get("record"):
            outcome["record"] = apply_record(db, run, opts["record"])
        if opts.get("into") and run.status == "succeeded":
            outcome["into"] = apply_into(db, run, opts["into"])
    except ApiError as e:
        db.rollback()
        outcome["error"] = {"code": e.code, "message": e.message}
    except Exception:
        log.exception("table write failed run=%s", run.id)
        db.rollback()
        outcome["error"] = {"code": "internal_error", "message": "The table write failed; the run itself is settled."}
    run = db.get(ApiRun, run.id)
    run.routing_opts = {**(run.routing_opts or {}), "table_outcome": outcome}
    db.commit()


def subject_identities(capability: str, payload: dict) -> list[tuple[str, str]]:
    """What an enrichment is about, in row identity terms."""
    p = payload if isinstance(payload, dict) else {}
    if capability == "contact.find":
        nd = _name_domain(p.get("first_name"), p.get("last_name"), None, norm_domain(p.get("company_domain")))
        return [("name_domain", nd)] if nd else []
    if capability in ("person.enrich", "contact.phone"):
        out = []
        if (li := norm_linkedin(p.get("profile_url"))):
            out.append(("linkedin", li))
        if (e := norm_email(p.get("email"))):
            out.append(("email", e))
        return out
    if capability.startswith("company."):
        d = norm_domain(p.get("domain"))
        return [("domain", d), ("company", d)] if d else []
    if capability == "social.profile":
        plat = platform_of(p.get("platform"))
        found = handle_from_url(p.get("handle"))
        h = found[1] if found else _norm_handle(p.get("handle"))
        if not plat or not h:
            return []
        return [("linkedin", f"in/{h}")] if plat == "linkedin" else [("handle", f"{plat}:{h}")]
    return []


def known_result(db: Session, run: ApiRun) -> dict | None:
    """A result of this enrichment for this subject, saved into one of the
    workspace's rows in the last 30 days, from the same environment. None when
    there is none, or the caller asked for a fresh one."""
    if run.capability not in KNOWN_SUBJECT_CAPS or (run.routing_opts or {}).get("fresh"):
        return None
    wanted = set(subject_identities(run.capability, run.input or {}))
    if not wanted:
        return None
    row_ids = set()
    for kind, value, rid in (db.query(RowIdentity.kind, RowIdentity.value, RowIdentity.row_id)
                             .filter(RowIdentity.organization_id == run.organization_id,
                                     RowIdentity.value.in_([v for _, v in wanted])).limit(200)):
        if (kind, value) in wanted:
            row_ids.add(rid)
    if not row_ids:
        return None
    cutoff = _now() - REUSE_WINDOW
    candidates = []
    for row in db.query(DataRow).filter(DataRow.id.in_(list(row_ids))):
        src = (row.sources or {}).get(run.capability)
        if not isinstance(src, dict) or not src.get("run_id"):
            continue
        try:
            at = datetime.fromisoformat(src["at"])
        except (TypeError, ValueError):
            continue
        if _aware(at) >= cutoff:
            candidates.append((_aware(at), src["run_id"], row))
    for at, run_id, row in sorted(candidates, key=lambda c: c[0], reverse=True):
        prior = db.query(ApiRun).options(undefer(ApiRun.result)).filter(ApiRun.id == run_id).first()
        if (prior is None or prior.organization_id != run.organization_id or prior.status != "succeeded"
                or prior.environment != run.environment or not isinstance(prior.result, dict)):
            continue
        t = db.get(DataTable, row.table_id)
        return {"prior": prior, "table": t.name if t else None, "key": row.key, "saved_at": at.isoformat()}
    return None


def subject_state(db: Session, org_id: str, kind: str | None, normalized: str | None) -> dict:
    """What the workspace's tables and suppression list say about a history
    subject: the rows that hold it, and whether it is suppressed."""
    from . import sendguard

    idents: list[tuple[str, str]] = []
    if kind == "email":
        idents = [("email", normalized)]
    elif kind == "linkedin" and normalized and normalized.startswith("in/"):
        idents = [("linkedin", normalized)]
    elif kind == "domain":
        idents = [("domain", normalized), ("company", normalized)]
    elif kind == "phone":
        idents = [("phone", normalized)]
    elif kind == "handle" and normalized:
        idents = [("handle", f"{p}:{normalized}") for p in sorted(PLATFORMS) if p != "linkedin"]
    elif kind == "url" and normalized and (found := handle_from_url("https://" + normalized)):
        idents = [("handle", f"{found[0]}:{found[1]}")]
    out = {"rows": [], "suppressed": None, "touch_index": []}
    if not idents:
        return out
    wanted = set(idents)
    row_ids = []
    for k, v, rid in (db.query(RowIdentity.kind, RowIdentity.value, RowIdentity.row_id)
                      .filter(RowIdentity.organization_id == org_id,
                              RowIdentity.value.in_([v for _, v in idents])).limit(200)):
        if (k, v) in wanted and rid not in row_ids:
            row_ids.append(rid)
    names = {}
    hidden = access.hidden_lists(db, org_id)
    for r in db.query(DataRow).filter(DataRow.id.in_(row_ids[:50])).order_by(DataRow.updated_at.desc()):
        if r.table_id in hidden:
            continue
        if r.table_id not in names:
            t = db.get(DataTable, r.table_id)
            names[r.table_id] = t.name if t else None
        out["rows"].append({"table": names[r.table_id], "key": r.key, "status": r.status, "touches": r.touches or 0,
                            "last_touch_at": _iso(r.last_touch_at), "saved": sorted(r.sources or {})})
    person = [i for i in idents if i[0] not in LOOKUP_ONLY]
    hits = suppression_hits(db, org_id, expand(db, org_id, person) if person else [])
    if hits:
        out["suppressed"] = suppression_out(hits[0])
    out["touch_index"] = sendguard.last_touches(db, org_id, expand(db, org_id, person) if person else [])
    return out
