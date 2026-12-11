"""python -m app.smoke.mailivery  (needs MAILIVERY_API_KEY and AGENTMAIL_API_KEY)

Warms one real AgentMail inbox for a few minutes and takes it back out:
status → start (5 a day, slow ramp) → status of the inbox → pause → resume
→ stop. start is the real test: Mailivery signs in to the inbox over
AgentMail's SMTP and IMAP with the inbox-scoped key before it starts, so a
start that succeeds proves the key and both protocols. stop deletes the
campaign and revokes the key, so nothing keeps running or billing."""
import os
import sys
import time

from ..adapters.mailivery import VERIFIED, MailiveryAdapter
from ._runner import main_for

INBOX = os.environ.get("SMOKE_INBOX", "smoke@smoke.routergrowth.com").strip().lower()
KEEP = os.environ.get("MAILIVERY_SMOKE_KEEP") == "1"
CONNECT = os.environ.get("SMOKE_CONNECT", "").strip().lower()
WAIT_S = int(os.environ.get("SMOKE_WAIT", "0") or 0)
TEST_ID = os.environ.get("SMOKE_TEST_ID", "").strip()
BLACKLIST = os.environ.get("SMOKE_BLACKLIST_DOMAIN", "routergrowth.com").strip().lower()
NEW = os.environ.get("MAILIVERY_SMOKE_NEW") == "1" or bool(sys.argv[1:])


class _Store:
    rows: dict = {}

    def __init__(self, provider="mailivery"):
        self.provider = provider

    def for_provider(self, provider): return _Store(provider)
    def get(self, kind, name): return self.rows.get((self.provider, kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (p, k, _), v in self.rows.items()
                                                           if p == self.provider and k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(self.provider, kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (p, k, _), v in self.rows.items() if p == self.provider and k == kind]
    def delete(self, kind, name): return self.rows.pop((self.provider, kind, name), None) is not None
    def held_elsewhere(self, kind, external_id): return False


_Store().for_provider("agentmail").put("inbox", INBOX, INBOX, {"domain": INBOX.split("@")[-1], "display_name": "RouterGrowth Smoke"})


class _Scoped(MailiveryAdapter):
    context = {"organization_id": "org_smoke0001", "resources": _Store()}

    def execute(self, capability, payload, credential):
        resp = super().execute(capability, payload, credential)
        if WAIT_S and (payload.get("_plan") or {}).get("op") == "connect" and resp.status_code < 400:
            print(f"      connect_url: {resp.payload.get('connect_url')}\n      waiting {WAIT_S} s for the form ...", flush=True)
            time.sleep(WAIT_S)
        return resp


PAYLOADS = {
    "email.warmup_status": {},
    "email.warmup:start": {"inbox_id": INBOX, "emails_per_day": 5, "ramp_up": "slow"},
    "email.warmup_status:inbox": {"inbox_id": INBOX},
}
if NEW:
    PAYLOADS["email.placement_test:inbox"] = {"method": "inbox", "inbox_id": INBOX, "name": "smoke inbox test",
                                              "subject": "Quick question about your Q4 pipeline",
                                              "body": "Hi Sam,\n\nWould a 15 minute call next week make sense?\n\nAlex"}
PAYLOADS |= {
    "email.warmup:pause": {"inbox_id": INBOX, "action": "pause"},
    "email.warmup:resume": {"inbox_id": INBOX, "action": "resume"},
}
if not KEEP:
    PAYLOADS["email.warmup:stop"] = {"inbox_id": INBOX, "action": "stop"}
if NEW:
    PAYLOADS.update({
        "email.placement_test:seed_list": {"method": "seed_list", "name": "smoke seed list", "from_email": INBOX},
        "email.placement_results": {"test_id": TEST_ID} if TEST_ID else {},
        "email.blacklist_monitor:add": {"domain": BLACKLIST},
        "email.blacklist_status": {"domain": BLACKLIST},
        "email.blacklist_monitor:remove": {"domain": BLACKLIST, "action": "remove"},
    })
if NEW and CONNECT:
    PAYLOADS.update({
        "email.warmup:connect": {"inbox_id": CONNECT, "action": "connect"},
        "email.warmup_status:connected": {"inbox_id": CONNECT},
        "email.warmup:start_connected": {"inbox_id": CONNECT, "emails_per_day": 5, "ramp_up": "slow"},
        "email.warmup:stop_connected": {"inbox_id": CONNECT, "action": "stop"},
    })

if __name__ == "__main__":
    raise SystemExit(main_for("mailivery", _Scoped, PAYLOADS,
                              lambda s: bool(s.mailivery_api_key and s.agentmail_api_key), VERIFIED))
