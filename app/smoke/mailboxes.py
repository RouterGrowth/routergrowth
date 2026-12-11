"""python -m app.smoke.mailboxes <googlemail|outlook>  (needs COMPOSIO_API_KEY)"""
import importlib
import os
import sys

from ._runner import run

ADAPTERS = {"googlemail": "GoogleMailAdapter", "outlook": "OutlookAdapter"}


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


NS = {"googlemail": "gmail", "outlook": "outlook"}


def payloads(app: str, connected: bool) -> dict[str, dict]:
    app = NS[app]
    out = {f"{app}.account": {"name": "smoke"}, f"{app}.accounts": {}}
    if not connected:
        return out
    env, on = os.environ.get, {"account_id": "smoke"}
    out[f"{app}.messages"] = {**on, "limit": 5}
    out[f"{app}.messages:inbox"] = {**on, "folder": "inbox", "limit": 2}
    if env("MAILBOX_SMOKE_TO"):
        out[f"{app}.send"] = {**on, "to": [env("MAILBOX_SMOKE_TO")], "subject": "RouterGrowth smoke test",
                              "text": "Sent by the RouterGrowth mailbox smoke. You can delete it."}
    if env("MAILBOX_SMOKE_REPLY_TO") and env("MAILBOX_SMOKE_TO"):
        out[f"{app}.send:reply"] = {**on, "to": [env("MAILBOX_SMOKE_TO")], "in_reply_to": env("MAILBOX_SMOKE_REPLY_TO"),
                                    "text": "Reply sent by the RouterGrowth mailbox smoke. You can delete it."}
    return out


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ADAPTERS:
        print(f"usage: python -m app.smoke.mailboxes <{'|'.join(ADAPTERS)}> [capability ...]")
        return 2
    app = argv[0]
    mod = importlib.import_module(f"app.adapters.{app}")
    scoped = type("_Scoped", (getattr(mod, ADAPTERS[app]),), {"context": {"organization_id": "org_smoke0001", "resources": _Store()}})
    account = os.environ.get("COMPOSIO_SMOKE_ACCOUNT", "").strip()
    if account:
        scoped.context["resources"].put(mod.KIND, "smoke", account, {"status": "PENDING"})
    from ..config import get_settings
    return run(app, scoped, payloads(app, bool(account)), bool(get_settings().composio_api_key), mod.VERIFIED, argv[1:])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
