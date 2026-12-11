"""python -m app.smoke.tomba  (needs TOMBA_API_KEY + TOMBA_API_SECRET; about 1 credit)"""
from ..adapters.tomba import VERIFIED, TombaAdapter
from ._runner import main_for

PAYLOADS = {
    "contact.find": {"first_name": "Jordan", "last_name": "Rivera", "company_domain": "routergrowth.com"},
    "contact.verify": {"email": "hello@routergrowth.com"},
}
if __name__ == "__main__":
    raise SystemExit(main_for("tomba", TombaAdapter, PAYLOADS,
                              lambda s: bool(s.tomba_api_key and s.tomba_api_secret), VERIFIED))
