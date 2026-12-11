"""What a workspace ran lately, with the provider's own words on every failure."""

import argparse
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import selectinload

from ..billing import from_micro
from ..db import SessionLocal
from ..models import ApiRun, Organization, OrganizationMembership, User


def _org(db, who: str) -> Organization | None:
    if "@" not in who:
        return db.get(Organization, who)
    row = (db.query(OrganizationMembership.organization_id)
           .join(User, User.id == OrganizationMembership.user_id)
           .filter(User.email == who.strip().lower())
           .order_by(OrganizationMembership.created_at).first())
    return db.get(Organization, row[0]) if row else None


def runs(db, organization_id: str, days: int = 3, capability: str | None = None, limit: int = 200) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    q = (db.query(ApiRun).options(selectinload(ApiRun.attempts))
         .filter(ApiRun.organization_id == organization_id, ApiRun.created_at >= since))
    if capability:
        q = q.filter((ApiRun.capability == capability) | (ApiRun.endpoint == capability))
    out = []
    for r in q.order_by(ApiRun.created_at.desc()).limit(limit):
        out.append({
            "at": r.created_at.isoformat(timespec="seconds"), "run_id": r.id,
            "what": r.capability or f"raw: {r.endpoint}", "provider": r.provider or "", "status": r.status,
            "environment": r.environment, "charged": str(from_micro(r.charged_micro or 0)),
            "error_code": r.error_code, "error_message": r.error_message,
            "attempts": [{"provider": a.provider, "outcome": a.outcome, "duration_ms": a.duration_ms, "detail": a.detail}
                         for a in sorted(r.attempts, key=lambda a: a.created_at)],
        })
    return out


def _text(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        lines.append(f"{r['at']}  {r['run_id']}  {r['what']}  {r['provider']}  {r['status']}  ${r['charged']}  [{r['environment']}]")
        if r["error_code"] or r["error_message"]:
            lines.append(f"    error: {r['error_code'] or ''} {r['error_message'] or ''}".rstrip())
        for a in r["attempts"]:
            lines.append(f"    {a['provider']}: {a['outcome']} ({a['duration_ms'] or 0} ms) {a['detail'] or ''}".rstrip())
    return "\n".join(lines) if lines else "no runs in that window"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("who", help="organization id, or the email of a member")
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--capability", help="one capability or raw endpoint path")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    db = SessionLocal()
    try:
        org = _org(db, args.who)
        if org is None:
            print(f"no workspace for {args.who}")
            return 1
        rows = runs(db, org.id, days=args.days, capability=args.capability, limit=args.limit)
        if args.json:
            print(json.dumps({"organization_id": org.id, "runs": rows}, indent=2, default=str))
        else:
            print(f"workspace {org.id} ({getattr(org, 'name', '') or args.who}): {len(rows)} runs in the last {args.days} days")
            print(_text(rows))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
