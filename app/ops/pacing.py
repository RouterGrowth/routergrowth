"""Set one connected account's daily send ceiling."""

import argparse
from datetime import datetime, timezone

from sqlalchemy.orm.attributes import flag_modified

from .. import pacing
from ..db import SessionLocal
from ..models import Organization, OrganizationMembership, OrganizationResource, User


def _org_ids(db, who: str) -> list[str]:
    if who.startswith("org_"):
        return [who] if db.get(Organization, who) is not None else []
    return [m.organization_id for m in db.query(OrganizationMembership).join(
        User, User.id == OrganizationMembership.user_id).filter(User.email == who.strip().lower())]


def _accounts(db, org_id: str, capability: str | None = None) -> list[OrganizationResource]:
    kinds = {r["kind"] for c, r in pacing.RULES.items() if capability in (None, c)}
    return [r for kind in sorted(kinds) for r in pacing.account_rows(db, org_id, kind)]


def set_cap(db, org_id: str, name: str, capability: str, per_day: int | None) -> OrganizationResource:
    """Write (or, with None, remove) the account's ceiling for one capability."""
    row = next((r for r in _accounts(db, org_id, capability) if r.name.strip().lower() == name.strip().lower()), None)
    if row is None:
        raise SystemExit(f"No {pacing.RULES[capability]['kind'].replace('_', ' ')} named '{name}' in {org_id}.")
    meta = dict(row.meta or {})
    caps = {k: v for k, v in (meta.get(pacing.OVERRIDE_KEY) or {}).items() if k != capability}
    if per_day is not None:
        caps[capability] = per_day
    if caps:
        meta[pacing.OVERRIDE_KEY] = caps
    else:
        meta.pop(pacing.OVERRIDE_KEY, None)
    row.meta = meta
    flag_modified(row, "meta")
    db.commit()
    return row


def _line(db, org_id: str, row: OrganizationResource) -> str:
    now = datetime.now(timezone.utc)
    parts = []
    for capability, rule in pacing.RULES.items():
        if rule["kind"] != row.kind:
            continue
        raised = pacing.override(row.meta, capability)
        st = pacing.status(db, org_id, capability, row.external_id, now)
        parts.append(f"{capability} {st['sent_today']}/{st['daily_cap']} today" + (" (set here)" if raised else ""))
    return f"{org_id}  {row.name}  {row.external_id}  " + ", ".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show").add_argument("who", help="org id, or the email of a member")
    for name in ("set", "clear"):
        p = sub.add_parser(name)
        p.add_argument("who", help="org id, or the email of a member")
        p.add_argument("account", help="the account's name in the workspace, as linkedin.accounts lists it")
        p.add_argument("capability", choices=sorted(pacing.RULES))
        if name == "set":
            p.add_argument("per_day", type=int)
    args = parser.parse_args()
    db = SessionLocal()
    try:
        orgs = _org_ids(db, args.who)
        if not orgs:
            raise SystemExit(f"No workspace for '{args.who}'.")
        if args.cmd == "show":
            for org_id in orgs:
                for row in _accounts(db, org_id):
                    print(_line(db, org_id, row))
            return
        if len(orgs) > 1:
            raise SystemExit(f"'{args.who}' is in {len(orgs)} workspaces ({', '.join(orgs)}): pass the org id.")
        per_day = args.per_day if args.cmd == "set" else None
        if per_day is not None and not 1 <= per_day <= pacing.OVERRIDE_MAX[args.capability]:
            raise SystemExit(f"{args.capability} takes 1 to {pacing.OVERRIDE_MAX[args.capability]} a day.")
        print(_line(db, orgs[0], set_cap(db, orgs[0], args.account, args.capability, per_day)))
    finally:
        db.close()


if __name__ == "__main__":
    main()
