"""Turn an opt-in workspace feature on or off for a customer."""

import argparse

from .. import features
from ..db import SessionLocal
from ..models import Organization, OrganizationMembership, User, WorkspaceFeature


def _org_ids(db, who: str) -> list[str]:
    if who.startswith("org_"):
        return [who] if db.get(Organization, who) is not None else []
    return [m.organization_id for m in db.query(OrganizationMembership).join(
        User, User.id == OrganizationMembership.user_id).filter(User.email == who.strip().lower())]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("enable", "disable"):
        p = sub.add_parser(name)
        p.add_argument("who", help="org id, or the email of a member")
        p.add_argument("feature", choices=sorted(features.FEATURES))
    args = parser.parse_args()
    db = SessionLocal()
    try:
        if args.cmd == "list":
            for row in db.query(WorkspaceFeature).order_by(WorkspaceFeature.feature, WorkspaceFeature.enabled_at):
                org = db.get(Organization, row.organization_id)
                print(f"{row.feature:10} {row.organization_id}  {org.name if org else '?'}  since {row.enabled_at:%Y-%m-%d}")
            return
        orgs = _org_ids(db, args.who)
        if not orgs:
            raise SystemExit(f"No workspace for '{args.who}'.")
        for org_id in orgs:
            out = features.set_feature(db, org_id, args.feature, args.cmd == "enable", by="ops")
            print(f"{org_id}: {args.feature} {'on' if out[args.feature]['enabled'] else 'off'}"
                  + (f" ({out['note']})" if out.get("note") else ""))
    finally:
        db.close()


if __name__ == "__main__":
    main()
