"""python -m app.smoke.hunter  (needs HUNTER_API_KEY; about 2 credits)"""
from ..adapters.hunter import VERIFIED, HunterAdapter
from ._runner import main_for

PAYLOADS = {
    "contact.find": {"first_name": "Jordan", "last_name": "Rivera", "company_domain": "routergrowth.com"},
    "contact.verify": {"email": "hello@routergrowth.com"},
    "company.enrich": {"domain": "openrouter.ai"},
    "person.enrich": {"email": "hello@routergrowth.com"},
}
if __name__ == "__main__":
    raise SystemExit(main_for("hunter", HunterAdapter, PAYLOADS, lambda s: bool(s.hunter_api_key), VERIFIED))
