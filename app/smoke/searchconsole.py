"""python -m app.smoke.searchconsole  (needs COMPOSIO_API_KEY)"""
import os

from ..adapters.searchconsole import KIND, VERIFIED, SearchConsoleAdapter
from ._runner import main_for


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


class _Scoped(SearchConsoleAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}


ACCOUNT = os.environ.get("SEARCHCONSOLE_SMOKE_ACCOUNT", "").strip()
SITE = os.environ.get("SEARCHCONSOLE_SMOKE_SITE", "").strip()
if ACCOUNT:
    _Scoped.context["resources"].put(KIND, "smoke", ACCOUNT, {"status": "PENDING"})

PAYLOADS = {"searchconsole.account": {"name": "smoke"}, "searchconsole.accounts": {}}
if ACCOUNT:
    PAYLOADS["searchconsole.sites"] = {"account_id": "smoke"}
    PAYLOADS["searchconsole.performance"] = {"account_id": "smoke", "dimensions": ["query"], "limit": 5, **({"site": SITE} if SITE else {})}
    PAYLOADS["searchconsole.performance:by-day"] = {"account_id": "smoke", "dimensions": ["date"], "days": 7, **({"site": SITE} if SITE else {})}

if __name__ == "__main__":
    raise SystemExit(main_for("searchconsole", _Scoped, PAYLOADS, lambda s: bool(s.composio_api_key), VERIFIED))
