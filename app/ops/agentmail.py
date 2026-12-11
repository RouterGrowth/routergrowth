"""Monthly rental on AgentMail sending domains and inboxes."""

import argparse
import json
from datetime import datetime, timedelta, timezone

import httpx

from .. import billing, crm
from ..adapters.agentmail import API_BASE, DOMAIN_USD, INBOX_USD, RENEWAL_DAYS, TIMEOUT_S, ensure_pod, release
from ..config import get_settings
from ..db import SessionLocal
from ..models import CrmState, Organization, OrganizationResource
from ..pricing import at_workspace_markup, price, workspace_markup_bps

GRACE_DAYS = 7
KINDS = ("domain", "inbox")
LIST_MICRO = {"domain": price(DOMAIN_USD), "inbox": price(INBOX_USD)}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def internal_orgs(db) -> set[str]:
    """crm.internal_orgs without its side effect: that one creates the CRM's
    state row when it is missing, which a billing sweep must not do."""
    sources = db.query(CrmState).filter_by(key="sources").first()
    return crm._admin_orgs(db) | set(((sources.value if sources else None) or {}).get("orgs") or [])


def rented(db) -> list[OrganizationResource]:
    rows = (db.query(OrganizationResource).filter(OrganizationResource.provider == "agentmail",
                                                  OrganizationResource.kind.in_(KINDS)).all())
    return sorted(rows, key=lambda r: (r.kind != "inbox", r.created_at))


def due(row: OrganizationResource, now: datetime) -> bool:
    through = _parse((row.meta or {}).get("charged_through"))
    return through is None or through <= now


def charge_micro(db, row: OrganizationResource) -> int:
    """A month of this domain or inbox in the workspace's terms (partner rate or paid plan), like every call."""
    return at_workspace_markup(LIST_MICRO[row.kind], workspace_markup_bps(db, row.organization_id))


def _label(row: OrganizationResource) -> str:
    return f"Sending {'domain' if row.kind == 'domain' else 'inbox'} {row.name}"


def _row_view(row: OrganizationResource, now: datetime, db, internal: set[str]) -> dict:
    meta = row.meta or {}
    org = db.get(Organization, row.organization_id)
    return {"organization": getattr(org, "name", None) or row.organization_id,
            "organization_id": row.organization_id, "kind": row.kind, "name": row.name,
            "internal": row.organization_id in internal, "pod_id": meta.get("pod_id") or "",
            "charged_through": meta.get("charged_through") or "", "unpaid_since": meta.get("unpaid_since") or "",
            "due": row.organization_id not in internal and due(row, now),
            "charge": billing.from_micro(charge_micro(db, row))}


def listing(db) -> list[dict]:
    now, internal = _now(), internal_orgs(db)
    return [_row_view(r, now, db, internal) for r in rented(db)]


def _inboxes_on(db, row: OrganizationResource) -> int:
    return sum(1 for i in db.query(OrganizationResource).filter_by(
        organization_id=row.organization_id, provider="agentmail", kind="inbox")
        if (i.meta or {}).get("domain") == row.name)


def _settle(db, row_id: str, now: datetime, apply: bool, release_unpaid: bool, internal: set[str]) -> dict | None:
    """Charge one domain or inbox's next month if it is due; None when it is
    not (or is the team's own, or is gone)."""
    row = (db.query(OrganizationResource).filter_by(id=row_id)
           .populate_existing().with_for_update().one_or_none())
    if row is None or row.organization_id in internal or not due(row, now):
        db.commit()
        return None
    view = _row_view(row, now, db, internal)
    meta = dict(row.meta or {})
    if not meta.get("charged_through"):
        view["result"] = f"clock started, first renewal {(now + timedelta(days=RENEWAL_DAYS)).date()}"
        if apply:
            meta["charged_through"] = (now + timedelta(days=RENEWAL_DAYS)).isoformat()
            row.meta = meta
        db.commit()
        return view
    wallet = billing.get_or_create_wallet(db, row.organization_id)
    amount = charge_micro(db, row)
    if not billing.covers(wallet, amount):
        unpaid_since = meta.get("unpaid_since") or now.isoformat()
        overdue = (now - (_parse(unpaid_since) or now)).days
        view["result"] = f"insufficient balance (unpaid {overdue}d)"
        if apply:
            meta["unpaid_since"] = unpaid_since
            row.meta = meta
        db.commit()
        if release_unpaid and overdue >= GRACE_DAYS:
            if row.kind == "domain" and _inboxes_on(db, row):
                view["result"] += ", kept: inboxes still on it"
            else:
                view["result"] += ", released"
                if apply:
                    if release(row.kind, row.external_id):
                        db.delete(row)
                        db.commit()
                    else:
                        view["result"] = view["result"].replace(", released", ", release failed; retried next sweep")
        return view
    view["result"] = billing.seat_result(row.organization_id)
    if apply:
        meta["charged_through"] = (now + timedelta(days=RENEWAL_DAYS)).isoformat()
        meta["last_charge_at"] = now.isoformat()
        meta.pop("unpaid_since", None)
        row.meta = meta
        billing.charge_seat(db, wallet, amount, reference=f"agentmail:{row.external_id}",
                            note=f"{_label(row)}, {RENEWAL_DAYS} days")
    else:
        db.commit()
    return view


def renew(db, apply: bool = False, release_unpaid: bool = False) -> list[dict]:
    now, internal = _now(), internal_orgs(db)
    results = []
    for listed_row in rented(db):
        view = _settle(db, listed_row.id, now, apply, release_unpaid, internal)
        if view is not None:
            results.append(view)
    return results


def pod_check(domain: str = "") -> int:
    """What the adapter relies on, against the live account, on a throwaway pod that touches no
    workspace: the same client_id gives the same pod back, and (with --domain, a name nobody uses)
    a domain created inside a pod answers on the organization-level paths the adapter keeps using
    for status, setup link and delete. The domain is deleted again before the command returns."""
    key = get_settings().agentmail_api_key
    if not key:
        print("AGENTMAIL_API_KEY is not set.")
        return 2
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def call(method: str, path: str, **kwargs) -> httpx.Response:
        return httpx.request(method, f"{API_BASE}{path}", headers=headers, timeout=TIMEOUT_S, **kwargs)

    pod, again = ensure_pod("pod-check"), ensure_pod("pod-check")
    print(f"pod create           {pod or 'FAILED'}")
    if not pod:
        return 1
    print(f"pod create again     {again or 'FAILED'}  ({'same pod' if again == pod else 'NOT the same pod'})")
    seen = call("GET", f"/pods/{pod}")
    print(f"pod read             {seen.status_code}")
    ok = again == pod and seen.status_code < 400
    if domain:
        made = call("POST", f"/pods/{pod}/domains", json={"domain": domain, "feedback_enabled": True})
        body = made.json() if made.headers.get("content-type", "").startswith("application/json") else {}
        domain_id = body.get("domain_id")
        print(f"domain in the pod    {made.status_code}  pod_id={body.get('pod_id')}")
        ok = ok and bool(domain_id) and body.get("pod_id") == pod
        if domain_id:
            for label, method, path in (("status", "GET", f"/domains/{domain_id}"),
                                        ("setup link", "GET", f"/domains/{domain_id}/setup-link"),
                                        ("delete", "DELETE", f"/domains/{domain_id}")):
                r = call(method, path)
                print(f"  org-level {label:<10} {r.status_code}")
                ok = ok and r.status_code < 400
    gone = call("DELETE", f"/pods/{pod}")
    print(f"pod delete           {gone.status_code}")
    return 0 if ok and (gone.status_code < 400 or bool(domain)) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "renew", "pod-check"])
    parser.add_argument("--apply", action="store_true", help="write the charges (default is a dry run)")
    parser.add_argument("--release-unpaid", action="store_true",
                        help=f"delete domains and inboxes unpaid for {GRACE_DAYS} days or more at AgentMail")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--domain", default="", help="pod-check: also create and delete this unused domain inside the pod")
    args = parser.parse_args()
    if args.command == "pod-check":
        return pod_check(args.domain.strip().lower())
    db = SessionLocal()
    try:
        rows = listing(db) if args.command == "list" else renew(db, args.apply, args.release_unpaid)
        if args.json:
            print(json.dumps(rows, indent=2, default=str))
            return 0
        if not rows:
            print("Nothing due." if args.command == "renew" else "No AgentMail domains or inboxes.")
            return 0
        for r in rows:
            tail = r.get("result") or ("internal, not charged" if r["internal"] else
                                       "due" if r["due"] else f"paid through {r['charged_through'][:10]}")
            print(f"  {r['organization']:<28} {r['kind']:<6} {r['name']:<36} ${r['charge']:<8} {tail}"
                  f"  [{'pod ' + r['pod_id'] if r['pod_id'] else 'org level'}]")
        if args.command == "renew" and not args.apply:
            print(f"\n{len(rows)} row(s) due. Dry run: re-run with --apply to charge.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
