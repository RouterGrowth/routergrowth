"""python -m app.smoke.findymail  (needs FINDYMAIL_API_KEY; at most 1 finder credit and 1 verifier credit)"""
from ..adapters.findymail import VERIFIED, FindymailAdapter
from ._runner import main_for

PAYLOADS = {
    "contact.find": {"first_name": "Jane", "last_name": "Doe", "company_domain": "globex.com"},
    "contact.verify": {"email": "jane@globex.com"},
}
OPTIONAL = {
    "contact.phone:ceo": {"profile_url": "http://www.linkedin.com/in/jane-iyer"},
    "contact.verify:senate": {"email": "jane_doe@ssci.senate.gov"},
}
if __name__ == "__main__":
    import sys
    payloads = {**PAYLOADS, **{k: v for k, v in OPTIONAL.items() if k in sys.argv[1:]}}
    raise SystemExit(main_for("findymail", FindymailAdapter, payloads, lambda s: bool(s.findymail_api_key), VERIFIED))
