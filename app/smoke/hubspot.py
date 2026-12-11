"""python -m app.smoke.hubspot  (needs COMPOSIO_API_KEY)"""
import os

from ..adapters.hubspot import KIND, VERIFIED, HubSpotAdapter
from ._runner import main_for


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


class _Scoped(HubSpotAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}


ACCOUNT = os.environ.get("HUBSPOT_SMOKE_ACCOUNT", "").strip()
EMAIL = os.environ.get("HUBSPOT_SMOKE_EMAIL", "").strip()
if ACCOUNT:
    _Scoped.context["resources"].put(KIND, "smoke", ACCOUNT, {"status": "PENDING"})

PAYLOADS = {"hubspot.account": {"name": "smoke"}, "hubspot.accounts": {}}
if ACCOUNT and EMAIL:
    PAYLOADS["hubspot.upsert"] = {"account_id": "smoke", "contacts": [
        {"email": EMAIL, "name": "RouterGrowth Smoke", "title": "Test contact", "company": "RouterGrowth",
         "domain": "routergrowth.com", "profile_url": "https://www.linkedin.com/company/routergrowth"}]}

if __name__ == "__main__":
    raise SystemExit(main_for("hubspot", _Scoped, PAYLOADS, lambda s: bool(s.composio_api_key), VERIFIED))
