"""One-shot copy of the SQLite store into Postgres (Neon)."""

import argparse
import sys

from sqlalchemy import create_engine, func, select

from .db import Base, _normalize_url
from . import models


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default="/data/routergrowth.db",
                        help="path to the SQLite file (default: /data/routergrowth.db)")
    parser.add_argument("--target", default=None,
                        help="target database URL (default: DATABASE_URL from settings)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report row counts without writing anything")
    parser.add_argument("--allow-any-target", action="store_true",
                        help="permit a non-Postgres target (tests only)")
    args = parser.parse_args()

    from .config import get_settings
    target_url = _normalize_url(args.target or get_settings().database_url)
    if not target_url.startswith("postgresql") and not args.allow_any_target:
        print(f"refusing target '{target_url.split('://')[0]}://…': not Postgres. "
              "Set DATABASE_URL to the Neon URL (or pass --target).", file=sys.stderr)
        return 2

    source = create_engine(f"sqlite:///{args.source}")
    target = create_engine(target_url)

    Base.metadata.create_all(bind=target)

    tables = Base.metadata.sorted_tables
    with source.connect() as src:
        src_counts = {t.name: src.execute(select(func.count()).select_from(t)).scalar_one()
                      for t in tables}

    total = sum(src_counts.values())
    for name, n in src_counts.items():
        print(f"  source {name}: {n}")
    print(f"  source total: {total}")
    if args.dry_run:
        return 0

    with target.connect() as tgt:
        nonempty = [t.name for t in tables
                    if tgt.execute(select(func.count()).select_from(t)).scalar_one() > 0]
    if nonempty:
        print(f"refusing to write: target already has rows in {', '.join(nonempty)}. "
              "Migrate into an empty database.", file=sys.stderr)
        return 2

    with source.connect() as src, target.begin() as tgt:
        for table in tables:
            rows = [dict(r._mapping) for r in src.execute(table.select())]
            for i in range(0, len(rows), 500):
                tgt.execute(table.insert(), rows[i:i + 500])
            if rows:
                print(f"  copied {table.name}: {len(rows)}")

    with target.connect() as tgt:
        mismatches = []
        for table in tables:
            n = tgt.execute(select(func.count()).select_from(table)).scalar_one()
            if n != src_counts[table.name]:
                mismatches.append(f"{table.name}: source {src_counts[table.name]} != target {n}")
    if mismatches:
        print("VERIFICATION FAILED:\n  " + "\n  ".join(mismatches), file=sys.stderr)
        return 1

    print(f"done: {total} rows copied and verified across {len(tables)} tables")
    return 0


if __name__ == "__main__":
    sys.exit(main())
