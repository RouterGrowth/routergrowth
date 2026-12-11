"""python -m app.smoke.unipile  (needs UNIPILE_DSN + UNIPILE_API_KEY)"""
import os

from ..adapters.unipile import VERIFIED, UnipileAdapter
from ._runner import main_for


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]


class _Scoped(UnipileAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}


for _kind, _var in (("linkedin_account", "UNIPILE_SMOKE_LINKEDIN_ACCOUNT"), ("instagram_account", "UNIPILE_SMOKE_IG_ACCOUNT"),
                   ("whatsapp_account", "UNIPILE_SMOKE_WHATSAPP_ACCOUNT"), ("gmail_account", "UNIPILE_SMOKE_GMAIL_ACCOUNT")):
    if os.environ.get(_var, "").strip():
        _Scoped.context["resources"].put(_kind, "smoke", os.environ[_var].strip(), {"status": "OK"})


TARGET = os.environ.get("UNIPILE_SMOKE_TARGET", "")
IG_TARGET = os.environ.get("UNIPILE_SMOKE_IG_TARGET", "")
PAYLOADS = {
    "linkedin.accounts": {},
    "linkedin.account": {"name": "smoke"},
    "linkedin.profile": {"profile_url": TARGET or "https://www.linkedin.com/in/satyanadella"},
    "linkedin.search": {"keywords": "head of growth", "location": ["Lisbon"], "limit": 5},
    "linkedin.messages": {"limit": 5},
    "linkedin.invitations_sent": {},
    "instagram.accounts": {},
    "instagram.account": {"name": "smoke"},
    "instagram.profile": {"handle": IG_TARGET or "instagram"},
    "instagram.messages": {"limit": 5},
}
if TARGET:
    PAYLOADS["linkedin.invite"] = {"profile_url": TARGET, "message": "RouterGrowth smoke test, feel free to ignore."}
    PAYLOADS["linkedin.message"] = {"profile_url": TARGET, "text": "RouterGrowth smoke test, feel free to ignore."}
if IG_TARGET:
    PAYLOADS["instagram.message"] = {"handle": IG_TARGET, "text": "RouterGrowth smoke test, feel free to ignore."}
if os.environ.get("UNIPILE_SMOKE_WHATSAPP_ACCOUNT"):
    PAYLOADS.update({"whatsapp.accounts": {}, "whatsapp.account": {"name": "smoke"}, "whatsapp.messages": {"limit": 5}})
    if os.environ.get("UNIPILE_SMOKE_WHATSAPP_TARGET"):
        PAYLOADS["whatsapp.profile"] = {"phone": os.environ["UNIPILE_SMOKE_WHATSAPP_TARGET"]}
        PAYLOADS["whatsapp.message"] = {"phone": os.environ["UNIPILE_SMOKE_WHATSAPP_TARGET"], "text": "RouterGrowth smoke test."}
if os.environ.get("UNIPILE_SMOKE_GMAIL_ACCOUNT"):
    PAYLOADS.update({"gmail.accounts": {}, "gmail.account": {"name": "smoke"}, "gmail.messages": {"limit": 5}})
    if os.environ.get("UNIPILE_SMOKE_GMAIL_TARGET"):
        PAYLOADS["gmail.send"] = {"to": [os.environ["UNIPILE_SMOKE_GMAIL_TARGET"]], "subject": "RouterGrowth smoke test",
                                 "text": "RouterGrowth smoke test."}
if __name__ == "__main__":
    raise SystemExit(main_for("unipile", _Scoped, PAYLOADS, lambda s: bool(s.unipile_dsn and s.unipile_api_key), VERIFIED))
