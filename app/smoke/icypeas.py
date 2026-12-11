"""python -m app.smoke.icypeas  (needs ICYPEAS_API_KEY; about 1.2 credits)"""
from ..adapters.icypeas import VERIFIED, IcypeasAdapter
from ._runner import main_for

PAYLOADS = {
    "contact.find": {"first_name": "Jane", "last_name": "Doe", "company_domain": "icypeas.com"},
    "contact.verify": {"email": "hello@routergrowth.com"},
    "people.search": {"titles": ["CTO"], "company_domains": ["icypeas.com"], "limit": 3},
    "company.search": {"query": "email finder", "location": "FR", "limit": 3},
}
if __name__ == "__main__":
    raise SystemExit(main_for("icypeas", IcypeasAdapter, PAYLOADS, lambda s: bool(s.icypeas_api_key), VERIFIED))
