"""Privacy opt-outs, for requests that reach the operator by email (app/optouts.py)."""

import argparse
import json
import sys

from .. import optouts
from ..db import SessionLocal
from ..models import OptOut


def _idents(raw: list[str]) -> list[tuple[str, str]]:
    out, bad = [], []
    for r in raw:
        parsed = optouts.parse(r)
        (out.append(parsed) if parsed else bad.append(r))
    if bad:
        sys.exit("not an email, LinkedIn or social profile URL, or phone number: " + ", ".join(bad))
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    for name in ("report", "add", "purge", "remove"):
        p = sub.add_parser(name)
        p.add_argument("identifiers", nargs="+")
        if name == "add":
            p.add_argument("--note")
        if name == "purge":
            p.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        if args.cmd == "list":
            for o in db.query(OptOut).order_by(OptOut.created_at):
                print(f"{o.created_at:%Y-%m-%d}  {o.kind:8}  {optouts.display(o.kind, o.value)}  {o.source}"
                      f"  {o.requested_by or ''}  {o.note or ''}")
            return
        idents = _idents(args.identifiers)
        if args.cmd == "report":
            print(json.dumps(optouts.purge(db, idents, apply=False), indent=1, default=str))
        elif args.cmd == "add":
            new = optouts.add(db, idents, source="operator", note=args.note)
            report = optouts.purge(db, idents, apply=True)
            print(f"opted out: {[optouts.display(*i) for i in new] or 'already all opted out'}")
            print(f"removed: {report['rows']} table rows, {report['runs']} runs, in {len(report['workspaces'])} workspaces")
        elif args.cmd == "purge":
            report = optouts.purge(db, idents, apply=args.apply)
            verb = "removed" if args.apply else "would remove (pass --apply)"
            print(f"{verb}: {report['rows']} table rows, {report['runs']} runs, in {len(report['workspaces'])} workspaces")
        elif args.cmd == "remove":
            print(f"removed {optouts.remove(db, idents)} opt-outs")
    finally:
        db.close()


if __name__ == "__main__":
    main()
