"""python -m app.smoke.inboxkit <organization_id>  (needs PROVIDER_KEYS_SECRET)"""
import os
import sys

from ._runner import run


def payloads(connected: bool) -> dict[str, dict]:
    out = {"inboxkit.account": {"name": "smoke"}, "inboxkit.accounts": {}}
    if not connected:
        return out
    env = os.environ.get
    on = {"account_id": "smoke", **({"workspace": env("INBOXKIT_SMOKE_WORKSPACE")} if env("INBOXKIT_SMOKE_WORKSPACE") else {})}
    out["inboxkit.mailboxes"] = {**on, "limit": 5}
    out["inboxkit.domains"] = {**on, "limit": 5}
    if env("INBOXKIT_SMOKE_DOMAIN"):
        out["inboxkit.dns"] = {**on, "domains": [env("INBOXKIT_SMOKE_DOMAIN")]}
    out["inboxkit.health"] = {**on, "period": 30, "limit": 5}
    out["inboxkit.warmup"] = {**on, "limit": 5}
    out["inboxkit.placement"] = {"account_id": "smoke", "limit": 5}
    out["inboxkit.monitoring"] = {**on, "limit": 5}
    return out


def main(argv: list[str]) -> int:
    if not argv or not argv[0].startswith("org_"):
        print("usage: python -m app.smoke.inboxkit <organization_id> [disconnect | capability ...]")
        return 2
    from .. import keyvault
    from ..adapters import inboxkit
    from ..db import SessionLocal
    from ..executor import ResourceStore
    from ..models import Organization
    db = SessionLocal()
    try:
        if db.get(Organization, argv[0]) is None:
            print(f"no organization {argv[0]}")
            return 2
        store = ResourceStore(db, argv[0], "inboxkit")
        scoped = type("_Scoped", (inboxkit.InboxKitAdapter,), {"context": {"organization_id": argv[0], "resources": store}})
        if argv[1:] == ["disconnect"]:
            return run("inboxkit", scoped, {"inboxkit.account": {"name": "smoke", "disconnect": True}},
                       keyvault.configured(), inboxkit.VERIFIED, [])
        row = store.get(inboxkit.KIND, "smoke")
        connected = bool(row and (row["meta"] or {}).get("status") == "OK")
        return run("inboxkit", scoped, payloads(connected), keyvault.configured(), inboxkit.VERIFIED, argv[1:])
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
