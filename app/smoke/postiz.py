"""python -m app.smoke.postiz <organization_id>  (needs PROVIDER_KEYS_SECRET)"""
import os
import sys

from ._runner import run


def payloads(connected: bool) -> dict[str, dict]:
    out = {"postiz.account": {"name": "smoke"}, "postiz.accounts": {}}
    if not connected:
        return out
    on = {"account_id": "smoke"}
    out["postiz.channels"] = dict(on)
    out["postiz.posts"] = {**on, "limit": 5}
    channel = os.environ.get("POSTIZ_SMOKE_CHANNEL")
    if channel:
        out["postiz.post"] = {**on, "channels": [channel], "mode": "draft",
                              "text": "RouterGrowth smoke test: a draft, you can delete it."}
        if os.environ.get("POSTIZ_SMOKE_CHANNEL_ID"):
            out["postiz.analytics"] = {**on, "channel_id": os.environ["POSTIZ_SMOKE_CHANNEL_ID"], "days": 7}
    return out


def main(argv: list[str]) -> int:
    if not argv or not argv[0].startswith("org_"):
        print("usage: python -m app.smoke.postiz <organization_id> [disconnect | capability ...]")
        return 2
    from .. import keyvault
    from ..adapters import postiz
    from ..db import SessionLocal
    from ..executor import ResourceStore
    from ..models import Organization
    db = SessionLocal()
    try:
        if db.get(Organization, argv[0]) is None:
            print(f"no organization {argv[0]}")
            return 2
        store = ResourceStore(db, argv[0], "postiz")
        scoped = type("_Scoped", (postiz.PostizAdapter,), {"context": {"organization_id": argv[0], "resources": store}})
        if argv[1:] == ["disconnect"]:
            return run("postiz", scoped, {"postiz.account": {"name": "smoke", "disconnect": True}},
                       keyvault.configured(), postiz.VERIFIED, [])
        row = store.get(postiz.KIND, "smoke")
        connected = bool(row and (row["meta"] or {}).get("status") == "OK")
        return run("postiz", scoped, payloads(connected), keyvault.configured(), postiz.VERIFIED, argv[1:])
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
