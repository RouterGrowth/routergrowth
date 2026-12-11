"""Clients inside one workspace."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from . import access, billing
from .errors import err
from .models import ApiRun, ClientSetting, OrganizationResource, Suppression

NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
MAX_REPEAT_DAYS = 365
TAGGABLE = {"domain": "agentmail", "inbox": "agentmail", "gmail_account": "googlemail", "outlook_account": "outlook",
            "linkedin_account": "unipile", "instagram_account": "unipile", "whatsapp_account": "unipile"}
ACCOUNT_NETWORKS = ("gmail", "outlook", "linkedin", "instagram", "whatsapp")


def norm(value, *, required: bool = False) -> str:
    """A client name as stored: lowercase letters, digits, dot, dash, underscore, 40 at most. Empty: no client."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise err("invalid_request", "client is required: a short name such as \"acme\".")
        return ""
    name = str(value).strip().lower()
    if not NAME.fullmatch(name):
        raise err("invalid_request", "client is a short name: lowercase letters, digits, dots, dashes or "
                                     "underscores, 40 characters at most, starting with a letter or digit.")
    return name


def only(col, client: str):
    """Rows of exactly this client; the empty client also matches rows from before clients (NULL)."""
    return col == client if client else or_(col.is_(None), col == "")


def own_or_shared(col, client: str):
    """Rows of this client plus the workspace-wide ones."""
    return or_(col.is_(None), col == "", col == client) if client else or_(col.is_(None), col == "")


def of_resource(db: Session, row: OrganizationResource | None) -> str:
    if row is None:
        return ""
    meta = row.meta or {}
    own = str(meta.get("client") or "")
    if own or row.kind != "inbox":
        return own
    domain = str(meta.get("domain") or (row.name.split("@", 1)[1] if "@" in (row.name or "") else "")).lower()
    if not domain:
        return ""
    parent = (db.query(OrganizationResource)
              .filter_by(organization_id=row.organization_id, provider=row.provider, kind="domain", name=domain).first())
    return str((parent.meta or {}).get("client") or "") if parent is not None else ""


def _sender(db: Session, org_id: str, capability: str | None, payload: dict) -> OrganizationResource | None:
    p = payload if isinstance(payload, dict) else {}
    net = (capability or "").split(".", 1)[0]
    if net == "email":
        key = str(p.get("inbox_id") or "").strip().lower()
        if not key:
            return None
        return (db.query(OrganizationResource)
                .filter(OrganizationResource.organization_id == org_id, OrganizationResource.provider == "agentmail",
                        OrganizationResource.kind == "inbox",
                        or_(OrganizationResource.name == key, OrganizationResource.external_id == key)).first())
    if net in ACCOUNT_NETWORKS:
        q = db.query(OrganizationResource).filter(
            OrganizationResource.organization_id == org_id,
            OrganizationResource.provider == TAGGABLE[f"{net}_account"],
            OrganizationResource.kind == f"{net}_account")
        key = str(p.get("account_id") or "").strip()
        if key:
            return q.filter(or_(OrganizationResource.name == key, OrganizationResource.external_id == key)).first()
        rows = q.limit(2).all()
        return rows[0] if len(rows) == 1 else None
    return None


def of_sender(db: Session, org_id: str, capability: str | None, payload: dict) -> str:
    """The client of the mailbox or account a call goes through, or empty."""
    return of_resource(db, _sender(db, org_id, capability, payload))


def of_run(db: Session, org_id: str, capability: str | None, payload: dict, routing_opts: dict | None) -> str:
    """The client a run belongs to: its sender's tag, else the routing.client label."""
    label = norm((routing_opts or {}).get("client"))
    return of_sender(db, org_id, capability, payload) or label



def _find(db: Session, org_id: str, kinds: tuple[str, ...], name: str) -> OrganizationResource | None:
    key = str(name or "").strip()
    if not key:
        return None
    return (db.query(OrganizationResource)
            .filter(OrganizationResource.organization_id == org_id, OrganizationResource.kind.in_(kinds),
                    or_(OrganizationResource.name == key, OrganizationResource.name == key.lower(),
                        OrganizationResource.external_id == key)).first())


def tag(db: Session, row: OrganizationResource, client: str) -> None:
    meta = dict(row.meta or {})
    if client:
        meta["client"] = client
    else:
        meta.pop("client", None)
    row.meta = meta


def assign(db: Session, org_id: str, client, *, domains=None, inboxes=None, accounts=None) -> dict:
    """Tag domains, mailboxes and connected accounts with a client; an empty client removes the tag."""
    client = norm(client)
    wanted = [(("domain",), n, "domain") for n in (domains or [])]
    wanted += [(("inbox",), n, "inbox") for n in (inboxes or [])]
    wanted += [(tuple(f"{n}_account" for n in ACCOUNT_NETWORKS), n_, "account") for n_ in (accounts or [])]
    if not wanted:
        raise err("invalid_request", "Name what to tag: domains, inboxes or accounts (lists of names or ids).")
    if len(wanted) > 200 or not all(isinstance(n, str) for _, n, _ in wanted):
        raise err("invalid_request", "domains, inboxes and accounts are lists of names or ids, 200 in all at most.")
    done, missing = [], []
    for kinds, name, label in wanted:
        row = _find(db, org_id, kinds, name)
        if row is None:
            missing.append({"type": label, "name": name})
            continue
        access.require_account(db, row)
        tag(db, row, client)
        done.append({"type": label, "kind": row.kind, "name": row.name, "client": client or None})
    db.commit()
    return {"client": client or None, "assigned": done, "missing": missing,
            "note": ("Sends through these now use this client's repeat window and suppression list."
                     if client and done else "")}



def repeat_days(db: Session, org_id: str, client: str) -> int | None:
    """This client's own window, or None when it follows the workspace's."""
    if not client:
        return None
    row = db.query(ClientSetting).filter_by(organization_id=org_id, client=client).first()
    return None if row is None or row.repeat_touch_days is None else int(row.repeat_touch_days)


def set_repeat_days(db: Session, org_id: str, client: str, days) -> None:
    """days None hands the client back to the workspace's window."""
    client = norm(client, required=True)
    if days is not None:
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise err("invalid_request", "repeat_touch_days is a whole number of days (0 turns the guard off).")
        if not 0 <= days <= MAX_REPEAT_DAYS:
            raise err("invalid_request", f"repeat_touch_days is between 0 (off) and {MAX_REPEAT_DAYS}.")
    row = db.query(ClientSetting).filter_by(organization_id=org_id, client=client).first()
    if row is None:
        row = ClientSetting(organization_id=org_id, client=client, repeat_touch_days=days)
        db.add(row)
    else:
        row.repeat_touch_days = days
    db.commit()



def spend(db: Session, org_id: str, since: datetime | None = None, environment: str = "live") -> dict[str, dict]:
    """Runs and settled charges per client (the empty key: runs with no client)."""
    q = (db.query(func.coalesce(ApiRun.client, ""), func.count(ApiRun.id),
                  func.coalesce(func.sum(ApiRun.charged_micro), 0))
         .filter(ApiRun.organization_id == org_id, ApiRun.environment == environment))
    if since is not None:
        q = q.filter(ApiRun.created_at >= since)
    return {c or "": {"runs": int(n or 0), "charged": billing.from_micro(int(total or 0))}
            for c, n, total in q.group_by(func.coalesce(ApiRun.client, ""))}


def listing(db: Session, org_id: str, workspace_days: int, environment: str = "live") -> dict:
    """Every client of the workspace: what is tagged with it, its window, its suppressions and its spend."""
    now = datetime.now(timezone.utc)
    rows = (db.query(OrganizationResource)
            .filter(OrganizationResource.organization_id == org_id, OrganizationResource.kind.in_(list(TAGGABLE))).all())
    allowed = access.account_ids(db, org_id)
    by: dict[str, dict] = {}

    def entry(name: str) -> dict:
        return by.setdefault(name, {"client": name, "domains": [], "inboxes": [], "accounts": []})

    for r in rows:
        c = of_resource(db, r)
        if not c or (r.kind in access.ACCOUNT_KINDS and allowed is not None and r.id not in allowed):
            continue
        e = entry(c)
        if r.kind == "domain":
            e["domains"].append(r.name)
        elif r.kind == "inbox":
            e["inboxes"].append(r.name)
        else:
            e["accounts"].append({"network": r.kind.split("_", 1)[0], "name": r.name})
    settings = {s.client: s for s in db.query(ClientSetting).filter_by(organization_id=org_id)}
    sup = dict(db.query(Suppression.client, func.count(Suppression.id))
               .filter(Suppression.organization_id == org_id, Suppression.client.isnot(None), Suppression.client != "")
               .group_by(Suppression.client))
    month, total = spend(db, org_id, now - timedelta(days=30), environment), spend(db, org_id, None, environment)
    for name in set(settings) | set(sup) | {c for c in total if c}:
        entry(name)
    out = []
    for name in sorted(by):
        e = by[name]
        own = settings.get(name)
        days = own.repeat_touch_days if own is not None and own.repeat_touch_days is not None else None
        e.update({"repeat_touch_days": workspace_days if days is None else int(days),
                  "repeat_window": "workspace" if days is None else "own",
                  "suppressions": int(sup.get(name, 0)),
                  "last_30_days": month.get(name, {"runs": 0, "charged": "0"}),
                  "all_time": total.get(name, {"runs": 0, "charged": "0"})})
        out.append(e)
    return {"clients": out, "count": len(out),
            "unassigned": {"last_30_days": month.get("", {"runs": 0, "charged": "0"}),
                           "all_time": total.get("", {"runs": 0, "charged": "0"})},
            "next_step": ("Tag a domain, mailbox or connected account with POST /v1/clients/assign "
                          "{\"client\": \"acme\", \"domains\": [\"acme-mail.com\"]}." if not out else "")}
