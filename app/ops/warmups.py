"""Monthly renewal of the Mailivery seats: running inbox warm-ups, blacklist
monitors and repeating placement tests."""

import argparse
import json
from datetime import datetime, timedelta, timezone

from .. import billing
from ..adapters.base import parse_json
from ..adapters.mailivery import (DEFAULT_PER_DAY, MONITOR_MICRO, RENEWAL_DAYS, MailiveryAdapter, delete_monitor,
                                  disable_schedule, monthly_micro, pause_campaign, schedule_micro)
from ..db import SessionLocal
from ..models import Organization, OrganizationResource
from ..pricing import at_workspace_markup, workspace_markup_bps

GRACE_DAYS = 7
SEAT_KINDS = ("warmup", "blacklist", "placement_schedule")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def warmups(db, running_only: bool = False) -> list[OrganizationResource]:
    """Every Mailivery seat row (warm-ups, blacklist monitors, repeating tests)."""
    rows = db.query(OrganizationResource).filter(OrganizationResource.provider == "mailivery",
                                                 OrganizationResource.kind.in_(SEAT_KINDS)).all()
    return [r for r in rows if (r.meta or {}).get("status") == "active"] if running_only else rows


def due(row: OrganizationResource, now: datetime) -> bool:
    through = _parse((row.meta or {}).get("charged_through"))
    return through is None or through <= now


def list_micro(row: OrganizationResource) -> int:
    """A period of this seat at list price, as it runs now."""
    meta = row.meta or {}
    if row.kind == "blacklist":
        return MONITOR_MICRO
    if row.kind == "placement_schedule":
        return schedule_micro(meta.get("every") or "weekly", bool(meta.get("sender_hosted")))
    per_day = int(meta.get("emails_per_day") or DEFAULT_PER_DAY)
    return monthly_micro(per_day, hosted=meta.get("source", "agentmail") != "external")


def charge_micro(db, row: OrganizationResource) -> int:
    """A period in the workspace's terms (partner rate or paid plan)."""
    return at_workspace_markup(list_micro(row), workspace_markup_bps(db, row.organization_id))


def _note(row: OrganizationResource) -> str:
    meta = row.meta or {}
    if row.kind == "blacklist":
        return f"Blacklist monitor {row.name}, {RENEWAL_DAYS} days"
    if row.kind == "placement_schedule":
        return f"Placement test {row.name} repeating {meta.get('every')}, {RENEWAL_DAYS} days"
    return f"Inbox warm-up {row.name}, {meta.get('emails_per_day')} a day, {RENEWAL_DAYS} days"


def _row_view(row: OrganizationResource, now: datetime, db) -> dict:
    meta = row.meta or {}
    org = db.get(Organization, row.organization_id)
    return {"organization": getattr(org, "name", None) or row.organization_id,
            "organization_id": row.organization_id, "kind": row.kind, "inbox": row.name, "campaign_id": row.external_id,
            "status": meta.get("status") or "", "emails_per_day": meta.get("emails_per_day"),
            "charged_through": meta.get("charged_through") or "", "unpaid_since": meta.get("unpaid_since") or "",
            "due": meta.get("status") == "active" and due(row, now),
            "charge": billing.from_micro(charge_micro(db, row))}


def listing(db) -> list[dict]:
    now = _now()
    return [_row_view(r, now, db) for r in warmups(db)]


def _let_go(db, row: OrganizationResource, meta: dict) -> tuple[bool, str]:
    """End an unpaid seat at Mailivery. (done, what happened)."""
    if row.kind == "blacklist":
        shared = db.query(OrganizationResource.id).filter(
            OrganizationResource.provider == "mailivery", OrganizationResource.kind == "blacklist",
            OrganizationResource.external_id == row.external_id,
            OrganizationResource.organization_id != row.organization_id).first() is not None
        return (shared or delete_monitor(row.external_id)), "removed"
    if row.kind == "placement_schedule":
        try:
            r = disable_schedule(row.external_id, meta)
        except Exception:
            return False, "unscheduled"
        return (r is None or r.status_code < 400 or r.status_code == 404), "unscheduled"
    return pause_campaign(row.external_id), "paused"


def renew(db, apply: bool = False, pause_unpaid: bool = False) -> list[dict]:
    now = _now()
    results = []
    for listed_row in warmups(db, running_only=True):
        row = (db.query(OrganizationResource).filter_by(id=listed_row.id)
               .populate_existing().with_for_update().one())
        meta = dict(row.meta or {})
        if meta.get("status") != "active" or not due(row, now):
            db.commit()
            continue
        view = _row_view(row, now, db)
        amount = charge_micro(db, row)
        wallet = billing.get_or_create_wallet(db, row.organization_id)
        if not billing.covers(wallet, amount):
            unpaid_since = meta.get("unpaid_since") or now.isoformat()
            overdue = (now - (_parse(unpaid_since) or now)).days
            view["result"] = f"insufficient balance (unpaid {overdue}d)"
            if apply:
                meta["unpaid_since"] = unpaid_since
            gone = False
            if pause_unpaid and overdue >= GRACE_DAYS:
                if apply:
                    done, what = _let_go(db, row, meta)
                    failed = {"paused": "pause", "removed": "removal", "unscheduled": "unschedule"}[what]
                    view["result"] += f", {what}" if done else f", {failed} failed; retried next sweep"
                    if done and row.kind == "blacklist":
                        db.delete(row)
                        gone = True
                    elif done:
                        meta["status"] = "paused_unpaid"
                else:
                    view["result"] += ", removed" if row.kind == "blacklist" else (
                        ", unscheduled" if row.kind == "placement_schedule" else ", paused")
            if apply and not gone:
                row.meta = meta
            db.commit()
            results.append(view)
            continue
        view["result"] = billing.seat_result(row.organization_id)
        if apply:
            meta["charged_through"] = (now + timedelta(days=RENEWAL_DAYS)).isoformat()
            meta["last_charge_at"] = now.isoformat()
            if row.kind == "warmup":
                meta["paid_per_day"] = int(meta.get("emails_per_day") or DEFAULT_PER_DAY)
            meta.pop("unpaid_since", None)
            row.meta = meta
            billing.charge_seat(db, wallet, amount, reference=f"{row.kind}:{row.external_id}", note=_note(row))
        db.commit()
        results.append(view)
    return results


def hold_connected(db) -> list[dict]:
    """Look for the mailboxes the hosted form connected that no workspace has
    started yet: record them, hold any that started warming by themselves
    paused (nobody pays for them yet), and forget links nobody completed.
    MailiveryAdapter.settle_connect does the work, the way a status read does."""
    from ..executor import ResourceStore

    results = []
    rows = db.query(OrganizationResource).filter(OrganizationResource.provider == "mailivery",
                                                 OrganizationResource.kind == "connect").all()
    for row in rows:
        meta = dict(row.meta or {})
        if meta.get("campaign_id"):
            continue
        org, name, external_id = row.organization_id, row.name, row.external_id
        adapter = MailiveryAdapter(0)
        adapter.context = {"organization_id": org, "resources": ResourceStore(db, org, "mailivery")}
        settled = adapter.settle_connect(name, {"name": name, "external_id": external_id, "meta": meta})
        result = ("connected, held" if settled.get("held") else "connected") if settled.get("campaign_id") else (
            "waiting" if settled else "forgotten")
        results.append({"organization_id": org, "inbox": settled.get("email") or name, "result": result})
    return results


def plan() -> dict:
    """What the platform's Mailivery plan has left, read-only: the warm-up pool,
    the placement test wallet, and every blacklist monitor on the account (each
    one takes a plan slot, whichever workspaces share it)."""
    adapter = MailiveryAdapter(0)
    out = {}
    for key, path in (("pool", "/account/limits"), ("placement_test_wallet", "/inbox-placement-tests/wallet"),
                      ("blacklist_monitors", "/blacklists")):
        r = adapter._mailivery("GET", path)
        body = parse_json(r)
        out[key] = body.get("data") if r.status_code < 400 else {"error": r.status_code, "message": body.get("message")}
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "renew", "plan"])
    parser.add_argument("--apply", action="store_true", help="write the charges (default is a dry run)")
    parser.add_argument("--pause-unpaid", action="store_true", help=f"let go of seats unpaid for {GRACE_DAYS} days or more")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.command == "plan":
        print(json.dumps(plan(), indent=2, default=str))
        return 0
    db = SessionLocal()
    try:
        rows = listing(db) if args.command == "list" else renew(db, args.apply, args.pause_unpaid)
        if args.json:
            print(json.dumps(rows, indent=2, default=str))
            return 0
        if not rows:
            print("Nothing due." if args.command == "renew" else "No seats.")
            return 0
        for r in rows:
            tail = r.get("result") or ("due" if r["due"] else f"{r['status']}, paid through {r['charged_through'][:10]}")
            volume = f"{r['emails_per_day']!s:>3}/day" if r["kind"] == "warmup" else f"{r['kind']:<18}"
            print(f"  {r['organization']:<28} {r['inbox']:<32} {volume} ${r['charge']:<8} {tail}")
        if args.command == "renew" and not args.apply:
            print(f"\n{len(rows)} seat(s) due. Dry run: re-run with --apply to charge.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
