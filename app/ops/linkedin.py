"""Monthly rental on connected LinkedIn, Instagram, WhatsApp and Gmail accounts."""

import argparse
import json
from datetime import datetime, timedelta, timezone

from .. import billing
from ..adapters.unipile import (ACCOUNT_USD, DISCONNECTED, DROPPED, KINDS, PENDING, RENEWAL_DAYS, UnipileAdapter,
                                network_for_kind, send)
from ..config import get_settings
from ..db import SessionLocal
from ..models import Organization, OrganizationResource
from ..pricing import at_workspace_markup, price, workspace_markup_bps

GRACE_DAYS = 7
TRIAL_DAYS = 7
TRIAL = "unipile_trial"
TRIAL_KINDS = ("linkedin_account", "gmail_account")
PAID_MONTH = "unipile_paid_month"
CHARGE_MICRO = price(ACCOUNT_USD)


def charge_micro(db, organization_id: str) -> int:
    """A month's seat in the workspace's terms (partner rate or paid plan), like every call."""
    return at_workspace_markup(CHARGE_MICRO, workspace_markup_bps(db, organization_id))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _linked(db) -> list[OrganizationResource]:
    """Every registry row that got as far as a Unipile account (pending links did not)."""
    rows = (db.query(OrganizationResource).filter(OrganizationResource.provider == "unipile",
                                                  OrganizationResource.kind.in_(KINDS)).all())
    return [r for r in rows if not str(r.external_id).startswith(PENDING)]


def holds_seat(row: OrganizationResource) -> bool:
    """Pending links hold no Unipile seat, and neither does an account Unipile answers 404 for."""
    return not str(row.external_id).startswith(PENDING) and (row.meta or {}).get("status") != DISCONNECTED


def connected(db) -> list[OrganizationResource]:
    """Every account actually holding a Unipile seat."""
    return [r for r in _linked(db) if holds_seat(r)]


def refresh_statuses(db) -> list[dict]:
    """Record what Unipile says about every account, as linkedin.accounts does
    for one workspace. Only the status is written, under the row lock, so a
    rental clock a sweep or a callback just stamped is kept. Rows marked
    DISCONNECTED are asked again, so a 404 that was wrong corrects itself.
    Returns the accounts whose status changed."""
    s = get_settings()
    if not (s.unipile_dsn and s.unipile_api_key):
        return []
    adapter = UnipileAdapter(0)
    accounts = [(r.id, r.external_id) for r in _linked(db)]
    db.commit()
    changed = []
    for row_id, account_id in accounts:
        try:
            code, account = adapter._call("GET", f"/accounts/{account_id}")
        except Exception:
            break
        if code == 404:
            status = DISCONNECTED
        elif code < 400 and account.get("id"):
            status = adapter._status(account)
        else:
            continue
        row = (db.query(OrganizationResource).filter_by(id=row_id)
               .populate_existing().with_for_update().one_or_none())
        recorded = (row.meta or {}).get("status") if row is not None else None
        if row is None or row.external_id != account_id or recorded == status:
            db.commit()
            continue
        row.meta = {**(row.meta or {}), "status": status}
        db.commit()
        changed.append({"organization_id": row.organization_id, "account": row.name, "account_id": account_id,
                        "was": recorded, "status": status})
    return changed


def due(row: OrganizationResource, now: datetime) -> bool:
    through = _parse((row.meta or {}).get("charged_through"))
    return through is None or through <= now


def _row_view(row: OrganizationResource, now: datetime, db) -> dict:
    meta = row.meta or {}
    org = db.get(Organization, row.organization_id)
    return {"organization": getattr(org, "name", None) or row.organization_id,
            "organization_id": row.organization_id, "network": network_for_kind(row.kind)["label"],
            "account": row.name, "account_id": row.external_id,
            "status": meta.get("status") or "OK", "charged_through": meta.get("charged_through") or "",
            "unpaid_since": meta.get("unpaid_since") or "", "due": due(row, now),
            "charge": billing.from_micro(charge_micro(db, row.organization_id))}


def listing(db) -> list[dict]:
    now = _now()
    return [_row_view(r, now, db) for r in connected(db)]


def _hand_back(db, row: OrganizationResource, view: dict, apply: bool) -> None:
    view["result"] += " — seat handed back"
    if apply:
        if _release_seat(row):
            db.delete(row)
            db.commit()
        else:
            view["result"] = view["result"].replace(" — seat handed back", " — upstream release failed; kept for retry")


def _settle(db, row_id: str, now: datetime, apply: bool, disconnect_unpaid: bool) -> dict | None:
    """Charge one seat's next period if it is due; None when it is not (or
    is no longer a connected seat)."""
    row = (db.query(OrganizationResource).filter_by(id=row_id)
           .populate_existing().with_for_update().one_or_none())
    if row is None or not holds_seat(row) or not due(row, now):
        db.commit()
        return None
    trial = _trial_step(db, row, now, apply)
    if trial is not None:
        return trial
    meta = dict(row.meta or {})
    if meta.get("status") == DROPPED:
        lapsed_since = meta.get("lapsed_since") or now.isoformat()
        overdue = (now - (_parse(lapsed_since) or now)).days
        view = _row_view(row, now, db)
        view["result"] = f"login dropped, not charged ({overdue}d)"
        if apply:
            meta["lapsed_since"] = lapsed_since
            row.meta = meta
        db.commit()
        if disconnect_unpaid and overdue >= GRACE_DAYS:
            _hand_back(db, row, view, apply)
        return view
    meta.pop("lapsed_since", None)
    if apply and not meta.get("charged_through"):
        paid_through = take_paid_month(db, row.organization_id, row.kind, now) or take_dropped_month(db, row, now)
        if paid_through is not None:
            meta["charged_through"] = paid_through.isoformat()
            meta.pop("unpaid_since", None)
            row.meta = meta
            db.commit()
            return None
    view = _row_view(row, now, db)
    wallet = billing.get_or_create_wallet(db, row.organization_id)
    amount = charge_micro(db, row.organization_id)
    if not billing.covers(wallet, amount):
        unpaid_since = meta.get("unpaid_since") or now.isoformat()
        overdue = (now - (_parse(unpaid_since) or now)).days
        view["result"] = f"insufficient balance (unpaid {overdue}d)"
        if apply:
            meta["unpaid_since"] = unpaid_since
            row.meta = meta
        db.commit()
        if disconnect_unpaid and overdue >= GRACE_DAYS:
            _hand_back(db, row, view, apply)
        return view
    view["result"] = billing.seat_result(row.organization_id)
    if apply:
        meta["charged_through"] = (now + timedelta(days=RENEWAL_DAYS)).isoformat()
        meta["last_charge_at"] = now.isoformat()
        meta.pop("unpaid_since", None)
        row.meta = meta
        billing.charge_seat(db, wallet, amount, reference=row.external_id,
                            note=f"{network_for_kind(row.kind)['label']} account \"{row.name}\", {RENEWAL_DAYS} days")
    else:
        db.commit()
    return view


def renew(db, apply: bool = False, disconnect_unpaid: bool = False) -> list[dict]:
    now = _now()
    results = []
    for listed_row in connected(db):
        view = _settle(db, listed_row.id, now, apply, disconnect_unpaid)
        if view is not None:
            results.append(view)
    return results


def charge_on_connect(db, organization_id: str, kind: str, name: str) -> dict | None:
    """Charge the first period the moment an account connects, on the same
    locked clock the sweep renews it on. A seat already paid through a later
    date (a reconnect, a second callback, a sweep that got there first) is
    skipped; a wallet short of the month marks it unpaid, as a renewal would,
    and the hourly sweep charges it once the wallet is topped up."""
    row = (db.query(OrganizationResource)
           .filter_by(organization_id=organization_id, provider="unipile", kind=kind, name=name).first())
    if row is None:
        return None
    return _settle(db, row.id, _now(), apply=True, disconnect_unpaid=False)


def keep_paid_month(db, row: OrganizationResource, now: datetime | None = None) -> datetime | None:
    """A seat disconnected before its paid month ends leaves that month to the
    workspace: the next account it connects on the same network starts on it
    (2026-10-26: Instagram "rme" removed and reconnected as "rme-insta" four
    minutes later paid twice). Kept in its own row, beside the seats, so no
    listing or sweep ever sees it as an account. Returns the date kept, or
    None when nothing paid was left. Not committed here."""
    now = now or _now()
    through = _parse((row.meta or {}).get("charged_through"))
    if through is None or through <= now or (row.meta or {}).get("unpaid_since"):
        return None
    kept = (db.query(OrganizationResource)
            .filter_by(organization_id=row.organization_id, provider=PAID_MONTH, kind=row.kind, name=row.name).first())
    if kept is None:
        db.add(OrganizationResource(organization_id=row.organization_id, provider=PAID_MONTH, kind=row.kind,
                                    name=row.name, external_id=row.external_id, meta={"paid_through": through.isoformat()}))
    elif (_parse((kept.meta or {}).get("paid_through")) or now) < through:
        kept.external_id, kept.meta = row.external_id, {"paid_through": through.isoformat()}
    return through


def take_paid_month(db, organization_id: str, kind: str, now: datetime) -> datetime | None:
    """Use up the latest month a disconnected seat left on this network, if one
    is still running; spent ones are dropped. Not committed here."""
    best, best_row = None, None
    for kept in (db.query(OrganizationResource)
                 .filter_by(organization_id=organization_id, provider=PAID_MONTH, kind=kind).all()):
        through = _parse((kept.meta or {}).get("paid_through"))
        if through is None or through <= now:
            db.delete(kept)
        elif best is None or through > best:
            best, best_row = through, kept
    if best_row is not None:
        db.delete(best_row)
    return best


def _person(meta: dict) -> str:
    """Who is behind an account: the LinkedIn or Instagram handle, the WhatsApp number, the Gmail address."""
    return str(meta.get("public_identifier") or meta.get("username") or "").strip().lower()


def on_plan(db, organization_id: str) -> bool:
    """A monthly plan is in effect or billed. Also true for the unlimited team
    workspace and for a partner's provisioned workspaces, whose partner is billed."""
    from .. import plans

    org = db.get(Organization, organization_id)
    if org is None:
        return False
    return bool(billing.unlimited(org.id) or plans.current(org) or plans._live_subscription(db, org.id)
                or getattr(org, "provisioned_by_org_id", None))


def _trial_marker(db, organization_id: str, kind: str) -> OrganizationResource | None:
    return db.query(OrganizationResource).filter_by(organization_id=organization_id, provider=TRIAL, kind=kind).first()


def trial_open(db, organization_id: str, kind: str, label: str | None = None) -> bool:
    """This workspace can still take its trial connection on this network: it
    never took one, and it holds no account there. A link already minted and
    not signed in yet does not use it up: the same name can open it again."""
    if kind not in TRIAL_KINDS or _trial_marker(db, organization_id, kind) is not None:
        return False
    rows = (db.query(OrganizationResource)
            .filter_by(organization_id=organization_id, provider="unipile", kind=kind).all())
    return all(str(r.external_id).startswith(PENDING) and (label is None or r.name == label) for r in rows)


def may_connect(db, organization_id: str, kind: str | None = None, label: str | None = None) -> bool:
    """A new connected account comes with a monthly plan (Jordan, 2026-11-09:
    a workspace that never paid held two Gmail seats on the platform's Unipile
    bill), or with the trial connection (2026-11-10: the first sign-up from the
    LinkedIn ad built a list and stopped at the plan): one LinkedIn and one
    Gmail account, free for TRIAL_DAYS, removed at Unipile when the trial ends
    without a plan (_trial_step). Reconnecting a seat the workspace already
    holds is never refused: this only gates new ones."""
    return on_plan(db, organization_id) or (kind is not None and trial_open(db, organization_id, kind, label))


def _usd(micro: int) -> str:
    return f"{micro / 1_000_000:.3f}".rstrip("0").rstrip(".")


def plan_terms(db, organization_id: str) -> dict:
    """What starting a plan takes, for the messages that ask for one: the link
    that opens its checkout and what a seat then costs on it."""
    from .. import pay_links

    org = db.get(Organization, organization_id)
    plan = pay_links.suggested_plan(db, org) if org is not None else None
    details: dict = {"plans_url": get_settings().public_web_url.rstrip("/") + "/dashboard#/billing"}
    if plan is not None:
        details["start_plan"] = {"plan": plan.key, "name": plan.name, "price_monthly": f"{plan.monthly_cents / 100:.2f}",
                                 "seat_price": _usd(at_workspace_markup(CHARGE_MICRO, plan.markup_bps)),
                                 "url": pay_links.url(organization_id, "plan", plan.key)}
    return details


def _pitch(details: dict) -> str:
    """The plan in one sentence a person can act on: its price, that the fee
    comes back as credit, what the seat costs out of it, and the link."""
    plan = details.get("start_plan")
    if plan is None:
        return f"See the plans: {details['plans_url']}"
    return (f"{plan['name']} is ${plan['price_monthly']} a month and the whole fee is added to the balance as credit "
            f"for that month; a connected account is ${plan['seat_price']} every {RENEWAL_DAYS} days, paid from that "
            f"credit. Start it here (a secure checkout, no sign-in): {plan['url']}")


def plan_refusal(db, organization_id: str, label: str, kind: str | None = None):
    """The plan_required error a new connection gets, with a link that starts a plan."""
    from ..errors import err

    details = plan_terms(db, organization_id)
    if kind in TRIAL_KINDS and _trial_marker(db, organization_id, kind) is not None:
        lead = (f"The {TRIAL_DAYS}-day trial connection for {label} was already used in this workspace, so a new "
                f"{label} account needs a monthly plan.")
    elif kind in TRIAL_KINDS:
        lead = f"The trial connection covers one {label} account; another one needs a monthly plan."
    else:
        lead = f"Connecting a {label} account needs a monthly plan."
    return err("plan_required", f"{lead} {_pitch(details)} Once it is paid, run this step again.", details)


def trial_note(db, organization_id: str, net: dict, rows: list[dict]) -> str:
    """What an agent tells its user about plans next to an account listing:
    nothing on a plan; that connecting is free for TRIAL_DAYS when the trial
    is open; when a trial connection ends and what keeps it; that a new
    account needs a plan once the trial is used. rows are account_row()s."""
    if on_plan(db, organization_id):
        return ""
    label, kind = net["label"], net["kind"]
    pitch = _pitch(plan_terms(db, organization_id))
    trials = [r for r in rows if r.get("trial_until")]
    if trials:
        until = _parse(trials[0]["trial_until"])
        day = f"{until:%B} {until.day}" if until else "the end of the trial"
        return (f"\"{trials[0]['name']}\" is a trial connection, free until {day}: it is then removed from this "
                f"workspace unless a monthly plan has started. {pitch}")
    if trial_open(db, organization_id, kind):
        return (f"Connecting is free for {TRIAL_DAYS} days as a trial connection (one {label} account, no card). "
                f"To keep it connected after that, start a monthly plan: {pitch}")
    if not [r for r in rows if r.get("connected")]:
        return f"A new {label} account needs a monthly plan. {pitch}"
    return ""


def _trial_step(db, row: OrganizationResource, now: datetime, apply: bool) -> dict | None:
    """The trial connection's clock, run before any charge. None when the seat
    is not on trial (or a plan just took it over): the caller then bills it as
    usual. Otherwise the row's view: the trial started, is running, or ended
    without a plan and the account was removed at Unipile."""
    meta = dict(row.meta or {})
    planned = on_plan(db, row.organization_id)
    until = _parse(meta.get("trial_until"))
    marker = _trial_marker(db, row.organization_id, row.kind)
    person = _person(meta)
    if until is None:
        fresh = not any(meta.get(k) for k in ("charged_through", "last_charge_at", "unpaid_since"))
        others = (db.query(OrganizationResource.id)
                  .filter(OrganizationResource.organization_id == row.organization_id,
                          OrganizationResource.provider.in_(("unipile", PAID_MONTH)),
                          OrganizationResource.kind == row.kind, OrganizationResource.id != row.id).all())
        if planned or not fresh or row.kind not in TRIAL_KINDS or marker is not None or others:
            return None
    elif planned:
        if apply:
            meta.pop("trial_until", None)
            row.meta = meta
            if marker is not None:
                marker.meta = {**(marker.meta or {}), "converted_at": now.isoformat()}
            db.flush()
        return None
    view = _row_view(row, now, db)
    elsewhere = None
    if person:
        elsewhere = next((m for m in db.query(OrganizationResource)
                          .filter(OrganizationResource.provider == TRIAL, OrganizationResource.kind == row.kind,
                                  OrganizationResource.organization_id != row.organization_id).all()
                          if (m.meta or {}).get("person") == person), None)
    if elsewhere is not None:
        view["result"] = "trial already taken by this login in another workspace"
        if apply and marker is None:
            db.add(OrganizationResource(organization_id=row.organization_id, provider=TRIAL, kind=row.kind,
                                        name=row.name, external_id=row.external_id,
                                        meta={"person": person, "taken_elsewhere": True, "ended_at": now.isoformat()}))
        _hand_back(db, row, view, apply)
        return view
    if until is None:
        until = now + timedelta(days=TRIAL_DAYS)
        view["result"] = f"trial connection started, {TRIAL_DAYS} days"
        if apply:
            meta["trial_until"] = until.isoformat()
            row.meta = meta
            db.add(OrganizationResource(organization_id=row.organization_id, provider=TRIAL, kind=row.kind,
                                        name=row.name, external_id=row.external_id,
                                        meta={"person": person, "started_at": now.isoformat(), "until": until.isoformat()}))
        db.commit()
        return view
    if apply and marker is not None and person and not (marker.meta or {}).get("person"):
        marker.meta = {**(marker.meta or {}), "person": person}
    if now < until:
        view["result"] = f"trial connection, ends {until:%Y-%m-%d}"
        db.commit()
        return view
    view["result"] = "trial ended without a plan"
    if apply and marker is not None:
        marker.meta = {**(marker.meta or {}), "ended_at": now.isoformat()}
    _hand_back(db, row, view, apply)
    return view


def live_twin(db, organization_id: str, kind: str, meta: dict, exclude_id: str | None = None,
              exclude_external: str | None = None) -> OrganizationResource | None:
    """Another seat in this workspace, on the same network, for the same person,
    whose login works or is still syncing: a new sign-in for that person is a
    duplicate, never a second seat (2026-11-09: the dashboard offered Connect
    while the first Gmail login was still syncing, the same mailbox signed in
    again 17 s later and paid twice). A dropped login is not a twin: signing in
    under a new name is how its holder comes back (take_dropped_month)."""
    person = _person(meta)
    if not person:
        return None
    rows = (db.query(OrganizationResource)
            .filter(OrganizationResource.organization_id == organization_id, OrganizationResource.provider == "unipile",
                    OrganizationResource.kind == kind).all())
    for other in sorted(rows, key=lambda r: str((r.meta or {}).get("connected_at") or r.created_at)):
        if other.id == exclude_id or (exclude_external and other.external_id == exclude_external):
            continue
        other_meta = dict(other.meta or {})
        if holds_seat(other) and other_meta.get("status") in (None, "", "OK", "CONNECTING") and _person(other_meta) == person:
            return other
    return None


def take_dropped_month(db, row: OrganizationResource, now: datetime) -> datetime | None:
    """The person whose login dropped signed in under a new name instead of
    reconnecting: the new seat takes over the month the old one paid, so the
    same person is not charged twice. The old row loses its clock, so the sweep
    hands it back GRACE_DAYS later unless its login returns. Not committed here."""
    person = _person(row.meta or {})
    if not person:
        return None
    others = (db.query(OrganizationResource)
              .filter(OrganizationResource.organization_id == row.organization_id, OrganizationResource.provider == "unipile",
                      OrganizationResource.kind == row.kind, OrganizationResource.id != row.id)
              .with_for_update().all())
    for other in others:
        meta = dict(other.meta or {})
        through = _parse(meta.get("charged_through"))
        if meta.get("status") == DROPPED and _person(meta) == person and through is not None and through > now:
            meta.pop("charged_through")
            other.meta = meta
            return through
    return None


def _release_seat(row: OrganizationResource) -> bool:
    """Delete the account at Unipile so the platform stops paying for it."""
    s = get_settings()
    if not (s.unipile_dsn and s.unipile_api_key):
        return False
    adapter = UnipileAdapter(0)
    try:
        response = send("DELETE", adapter._base() + f"/accounts/{row.external_id}", headers=adapter._headers())
        return response.status_code < 400 or response.status_code == 404
    except Exception as exc:
        print(f"  warning: could not release {row.external_id} at Unipile: {exc.__class__.__name__}")
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["list", "renew"])
    parser.add_argument("--apply", action="store_true", help="write the charges (default is a dry run)")
    parser.add_argument("--disconnect-unpaid", action="store_true",
                        help=f"hand back seats unpaid for {GRACE_DAYS} days or more")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        rows = listing(db) if args.command == "list" else renew(db, args.apply, args.disconnect_unpaid)
        if args.json:
            print(json.dumps(rows, indent=2, default=str))
            return 0
        if not rows:
            print("Nothing due." if args.command == "renew" else "No connected Unipile accounts.")
            return 0
        for r in rows:
            tail = r.get("result") or ("due" if r["due"] else f"paid through {r['charged_through'][:10]}")
            print(f"  {r['organization']:<28} {r['account']:<16} ${r['charge']:<8} {tail}")
        if args.command == "renew" and not args.apply:
            print(f"\n{len(rows)} account(s) due. Dry run: re-run with --apply to charge.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
