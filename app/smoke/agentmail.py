"""python -m app.smoke.agentmail  (needs AGENTMAIL_API_KEY)"""
from ..adapters.agentmail import VERIFIED, AgentMailAdapter
from ._runner import main_for


class _Store:
    rows: dict = {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, n), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]


class _Scoped(AgentMailAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}


DOMAIN = "smoke.routergrowth.com"
INBOX = f"smoke@{DOMAIN}"
PAYLOADS = {
    "email.domain": {"domain": DOMAIN},
    "email.inboxes": {},
    "email.inbox": {"name": "smoke", "domain": DOMAIN, "display_name": "RouterGrowth smoke"},
    "email.send": {"inbox_id": INBOX, "to": [INBOX], "subject": "RouterGrowth smoke",
                   "text": "If you can read this, the send path works."},
    "email.messages": {"inbox_id": INBOX, "limit": 5},
}
if __name__ == "__main__":
    raise SystemExit(main_for("agentmail", _Scoped, PAYLOADS, lambda s: bool(s.agentmail_api_key), VERIFIED))
