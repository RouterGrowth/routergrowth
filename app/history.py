"""Auto-derived history: everything this organization has done to one subject."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from typing import Iterator
from urllib.parse import urlsplit

from sqlalchemy import Text, cast, func
from sqlalchemy.orm import Session, selectinload, undefer

from . import access, billing
from .errors import ApiError, err
from .models import ApiRun

KINDS = ("email", "domain", "linkedin", "url", "handle", "phone", "text")

EMAIL_SENDS = ("email.send", "gmail.send", "outlook.send")
TOUCH_CHANNELS = {
    **{capability: "email" for capability in EMAIL_SENDS},
    "whatsapp.message": "whatsapp_message",
    "linkedin.invite": "linkedin_invite",
    "linkedin.message": "linkedin_message",
    "instagram.message": "instagram_message",
}

REUSABLE = {"contact.find", "contact.verify", "contact.phone", "person.enrich",
            "company.enrich", "company.funding", "company.signals", "company.technologies",
            "linkedin.profile", "seo.domain_overview", "seo.backlinks", "seo.ranked_keywords",
            "seo.page_audit", "web.scrape", "social.profile"}

PRIMARY_FIELDS = {"email", "domain", "profile_url", "linkedin_url", "url", "handle", "phone",
                  "name", "first_name+last_name"}

MAX_SCAN = 2000
SCAN_BATCH = 50
MAX_ITEMS = 200
MAX_SUBJECTS = 200

_SOCIAL_HOSTS = ("linkedin.com", "x.com", "twitter.com", "instagram.com", "tiktok.com",
                 "youtube.com", "reddit.com", "facebook.com", "threads.net", "github.com")



def _host_and_path(value: str) -> tuple[str, str] | None:
    """(host, path) for anything URL-shaped, scheme optional; None otherwise."""
    v = value.strip()
    if not v or " " in v:
        return None
    if "://" not in v:
        if "/" not in v and not v.lower().startswith("www."):
            return None
        v = "https://" + v
    try:
        parts = urlsplit(v)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if not host or "." not in host:
        return None
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/+$", "", parts.path or "")
    return host, path


def detect_kind(q: str) -> str:
    s = q.strip()
    if "@" in s and "/" not in s and " " not in s and s.count("@") == 1 and not s.startswith("@"):
        return "email"
    if s.startswith("@") and " " not in s:
        return "handle"
    digits = re.sub(r"\D", "", s)
    if digits and len(digits) >= 7 and re.fullmatch(r"[+\d][\d\s().-]*", s):
        return "phone"
    if re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", s):
        return "domain"
    hp = _host_and_path(s)
    if hp:
        host, path = hp
        if host.endswith("linkedin.com") and path:
            return "linkedin"
        if path in ("", "/"):
            return "domain"
        return "url"
    return "text"


def normalize(value: str, kind: str) -> str | None:
    """The canonical form of `value` when read as `kind`; None if it is not one."""
    s = value.strip()
    if not s:
        return None
    if kind == "email":
        s = s.lower()
        return s if ("@" in s and " " not in s and "/" not in s) else None
    if kind == "domain":
        if "@" in s and " " not in s:
            return s.rsplit("@", 1)[1].lower() or None
        hp = _host_and_path(s)
        if hp:
            return hp[0]
        s = s.lower()
        return s if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", s) else None
    if kind == "linkedin":
        hp = _host_and_path(s)
        if not hp or not hp[0].endswith("linkedin.com"):
            return None
        path = hp[1].lower().strip("/")
        m = re.match(r"(in|company|school)/([^/?#]+)", path)
        return f"{m.group(1)}/{m.group(2)}" if m else None
    if kind == "url":
        hp = _host_and_path(s)
        if not hp:
            return None
        host, path = hp
        return f"{host}{path.lower() if host in _SOCIAL_HOSTS else path}" if path else host
    if kind == "handle":
        hp = _host_and_path(s)
        if hp:
            host, path = hp
            if not any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS):
                return None
            segs = [p for p in path.split("/") if p]
            if not segs:
                return None
            last = segs[-1]
            return last.lstrip("@").lower() or None
        if " " in s:
            return None
        return s.lstrip("@").lower() or None
    if kind == "phone":
        digits = re.sub(r"\D", "", s)
        return digits if len(digits) >= 7 else None
    return re.sub(r"\s+", " ", s).casefold()


def _matches(kind: str, wanted: str, candidate: str) -> bool:
    if kind == "domain":
        return candidate == wanted or candidate.endswith("." + wanted)
    if kind == "phone":
        if candidate == wanted:
            return True
        short, long_ = sorted((candidate, wanted), key=len)
        return len(short) >= 8 and long_.endswith(short)
    if kind == "text":
        if candidate == wanted:
            return True
        return (len(wanted) >= 4 and len(candidate) <= 200
                and re.search(rf"(?<!\w){re.escape(wanted)}(?!\w)", candidate) is not None)
    return candidate == wanted



def _walk(obj, path: str = "") -> Iterator[tuple[str, str]]:
    """Every string leaf in a JSON document as (dotted path, value)."""
    if isinstance(obj, dict):
        first, last = obj.get("first_name"), obj.get("last_name")
        if isinstance(first, str) and isinstance(last, str) and first and last:
            yield (f"{path}.first_name+last_name" if path else "first_name+last_name",
                   f"{first} {last}")
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        yield path, obj


def _matched_paths(doc, where: str, kind: str, wanted: str, cap: int = 5) -> list[dict]:
    """Where `wanted` occurs in `doc`. `exact` means the value is itself a `kind`
    naming the subject (an email for an email query), not a looser hit such as an
    email at a queried domain or a URL on it."""
    hits: list[dict] = []
    for path, value in _walk(doc):
        if len(value) > 2000:
            continue
        norm = normalize(value, kind)
        if norm is not None and _matches(kind, wanted, norm):
            hits.append({"in": where, "path": path,
                         "exact": norm == wanted and detect_kind(value) == kind})
            if len(hits) >= cap:
                break
    return hits


def _needle(kind: str, wanted: str) -> str | None:
    """A cheap case-insensitive substring every match must contain, for the SQL prefilter."""
    if kind == "phone":
        return None
    if kind == "linkedin":
        return wanted.split("/", 1)[1]
    if kind == "text":
        words = sorted(wanted.split(" "), key=len)
        return words[-1] if words and len(words[-1]) >= 3 else None
    if kind == "url":
        return wanted.split("/", 1)[0] if "/" not in wanted else wanted
    return wanted



def parse_subject(q: str, kind: str | None) -> tuple[str, str]:
    q = (q or "").strip()
    if not q:
        raise err("invalid_request", "Pass the subject to look up: an email, domain, LinkedIn URL, URL, handle, phone or name.")
    if len(q) > 500:
        raise err("invalid_request", "Subject is too long (max 500 characters).")
    k = (kind or detect_kind(q)).lower()
    if k not in KINDS:
        raise err("invalid_request", f"Unknown kind '{kind}'. One of: {', '.join(KINDS)}.")
    norm = normalize(q, k)
    if norm is None:
        raise err("invalid_request", f"'{q}' does not read as a {k}. Pass kind explicitly or use another identifier.")
    return k, norm


def _candidate_runs(db: Session, organization_id: str, kind: str, wanted: str):
    """Newest first, a few at a time: a result can be hundreds of KB, and one
    lookup may examine MAX_SCAN of them. A batch is dropped before the next
    loads, and a caller that stops early never loads the rest."""
    q = db.query(ApiRun.id).filter(ApiRun.organization_id == organization_id)
    mine = access.run_condition(db, organization_id)
    if mine is not None:
        q = q.filter(mine)
    needle = _needle(kind, wanted)
    if needle and needle.isascii():
        pattern = "%" + needle.lower().replace("\\", "\\\\").replace("%", "\\%") + "%"
        q = q.filter((func.lower(cast(ApiRun.input, Text)).like(pattern, escape="\\"))
                     | (func.lower(cast(ApiRun.result, Text)).like(pattern, escape="\\")))
    ids = [run_id for (run_id,) in q.order_by(ApiRun.created_at.desc()).limit(MAX_SCAN)]
    for start in range(0, len(ids), SCAN_BATCH):
        part = ids[start:start + SCAN_BATCH]
        loaded = {r.id: r for r in db.query(ApiRun).options(selectinload(ApiRun.attempts), undefer(ApiRun.result))
                  .filter(ApiRun.id.in_(part))}
        for run_id in part:
            if run_id in loaded:
                yield loaded[run_id]


def _item(run: ApiRun, matched: list[dict]) -> dict:
    return {
        "run_id": run.id,
        "status": run.status,
        "kind": "endpoint" if run.endpoint else "capability",
        "capability": run.capability,
        "endpoint": run.endpoint,
        "provider": run.provider,
        "touch": TOUCH_CHANNELS.get(run.capability or ""),
        "charged": billing.from_micro(run.charged_micro) if run.charged_micro is not None else None,
        "created_at": run.created_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "input": run.input,
        "matched": matched,
        "poll_url": f"/v1/runs/{run.id}",
        **({"error": {"code": run.error_code, "message": run.error_message}} if run.error_code else {}),
    }


def lookup(db: Session, organization_id: str, q: str, kind: str | None = None,
           limit: int = 50) -> dict:
    """Every run on record for one subject, newest first, with what it means."""
    k, wanted = parse_subject(q, kind)
    limit = max(1, min(int(limit or 50), MAX_ITEMS))
    items: list[dict] = []
    scanned = 0
    truncated = False
    for run in _candidate_runs(db, organization_id, k, wanted):
        scanned += 1
        matched = (_matched_paths(run.input or {}, "input", k, wanted)
                   + _matched_paths(run.result or {}, "result", k, wanted))
        if not matched:
            continue
        if len(items) >= limit:
            truncated = True
            break
        items.append(_item(run, matched))
    return {"subject": {"query": q.strip(), "kind": k, "normalized": wanted},
            **_summarize(items, truncated, scanned)}


def _summarize(items: list[dict], truncated: bool, scanned: int) -> dict:
    touches = [{"run_id": i["run_id"], "capability": i["capability"], "channel": i["touch"],
                "status": i["status"], "provider": i["provider"], "created_at": i["created_at"]}
               for i in items if i["touch"]]
    sent = [t for t in touches if t["status"] == "succeeded"]
    reusable = [i for i in items
                if i["status"] == "succeeded" and i["capability"] in REUSABLE
                and any(m["in"] == "input" and m["exact"] and m["path"] in PRIMARY_FIELDS
                        for m in i["matched"])]
    charged = sum(billing.to_micro(i["charged"]) for i in items if i["charged"])
    hints = []
    if not items:
        hints.append("No run on record mentions this subject. Only calls made through RouterGrowth by "
                     "this organization are visible here; anything done elsewhere is not.")
    else:
        if sent:
            hints.append(f"Already contacted: {len(sent)} successful touch(es), the latest on "
                         f"{sent[0]['created_at'][:10]} via {sent[0]['channel']}. Do not send again "
                         "without the user's say-so.")
        else:
            hints.append("No successful outbound touch on record: nothing has been sent to this "
                         "subject through RouterGrowth.")
        if reusable:
            r = reusable[0]
            hints.append(f"A paid {r['capability']} result for this subject exists (run {r['run_id']}, "
                         f"{r['created_at'][:10]}). Read it with get_run before buying it again.")
    if truncated:
        hints.append("More matches than the limit; raise limit or narrow with kind.")
    return {
        "count": len(items),
        "truncated": truncated,
        "scanned": scanned,
        "first_seen": items[-1]["created_at"] if items else None,
        "last_seen": items[0]["created_at"] if items else None,
        "by_status": dict(Counter(i["status"] for i in items)),
        "by_capability": dict(Counter(i["capability"] or f"raw {i['endpoint']}" for i in items)),
        "charged": billing.from_micro(charged),
        "touches": touches,
        "last_touch": sent[0] if sent else None,
        "reusable": [{"run_id": r["run_id"], "capability": r["capability"], "provider": r["provider"],
                      "created_at": r["created_at"], "poll_url": r["poll_url"]} for r in reusable[:10]],
        "hints": hints,
        "items": items,
    }


def lookup_many(db: Session, organization_id: str, subjects: list[str], kind: str | None = None) -> dict:
    """Compact history per subject: the dedupe pass before a batch."""
    if not isinstance(subjects, list) or not 1 <= len(subjects) <= MAX_SUBJECTS:
        raise err("invalid_request", f"subjects must contain 1 to {MAX_SUBJECTS} strings.")
    rows = []
    for s in subjects:
        if not isinstance(s, str):
            raise err("invalid_request", "Each subject must be a string.")
        try:
            h = lookup(db, organization_id, s, kind, limit=MAX_ITEMS)
        except ApiError as e:
            if e.code != "invalid_request":
                raise
            rows.append({"subject": {"query": s, "kind": kind, "normalized": None},
                         "error": e.message, "count": 0, "seen": False})
            continue
        rows.append({
            "subject": h["subject"], "seen": h["count"] > 0, "count": h["count"],
            "last_seen": h["last_seen"], "charged": h["charged"],
            "contacted": h["last_touch"] is not None, "last_touch": h["last_touch"],
            "reusable": h["reusable"][:1],
            "by_capability": h["by_capability"],
        })
    seen = sum(1 for r in rows if r["seen"])
    contacted = sum(1 for r in rows if r.get("contacted"))
    return {"count": len(rows), "seen": seen, "unseen": len(rows) - seen, "contacted": contacted,
            "hints": [f"{len(rows) - seen} of {len(rows)} subjects have no run on record; "
                      f"{contacted} were already contacted through RouterGrowth."],
            "items": rows}
