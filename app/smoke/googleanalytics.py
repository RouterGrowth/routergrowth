"""python -m app.smoke.googleanalytics  (needs COMPOSIO_API_KEY)"""
import os

from ..adapters.googleanalytics import KIND, VERIFIED, GoogleAnalyticsAdapter
from ._runner import main_for


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None


class _Scoped(GoogleAnalyticsAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}


ACCOUNT = os.environ.get("GOOGLEANALYTICS_SMOKE_ACCOUNT", "").strip()
PROPERTY = os.environ.get("GOOGLEANALYTICS_SMOKE_PROPERTY", "").strip()
if ACCOUNT:
    _Scoped.context["resources"].put(KIND, "smoke", ACCOUNT, {"status": "PENDING"})

PAYLOADS = {"googleanalytics.account": {"name": "smoke"}, "googleanalytics.accounts": {}}
if ACCOUNT:
    which = {"property": PROPERTY} if PROPERTY else {}
    PAYLOADS["googleanalytics.properties"] = {"account_id": "smoke"}
    PAYLOADS["googleanalytics.report"] = {"account_id": "smoke", "days": 7, **which}
    PAYLOADS["googleanalytics.report:by-channel"] = {"account_id": "smoke", "metrics": ["sessions", "engagement_rate"],
                                                     "dimensions": ["channel"], "limit": 5, **which}

if __name__ == "__main__":
    raise SystemExit(main_for("googleanalytics", _Scoped, PAYLOADS, lambda s: bool(s.composio_api_key), VERIFIED))
