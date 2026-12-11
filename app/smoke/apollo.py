"""python -m app.smoke.apollo  (needs APOLLO_API_KEY; about 3 credits)"""
from ..adapters.apollo import VERIFIED, ApolloAdapter
from ._runner import main_for

PAYLOADS = {
    "contact.find": {"first_name": "Jordan", "last_name": "Rivera", "company_domain": "routergrowth.com"},
    "person.enrich": {"email": "hello@routergrowth.com"},
    "company.enrich": {"domain": "openrouter.ai"},
}
OPTIONAL = {
    "contact.find:openrouter": {"first_name": "Alex", "last_name": "Atallah", "company_domain": "openrouter.ai"},
    "person.enrich:linkedin": {"profile_url": "https://www.linkedin.com/in/alexatallah"},
    "company.funding:globex": {"domain": "globex.com"},
    "company.search:galois": {"query": "Galois", "location": "United States", "limit": 3},
    "people.search:globex": {"company_domains": ["globex.com"], "titles": ["CEO", "CTO"], "limit": 2},
    "people.search:preview": {"company_domains": ["globex.com"], "titles": ["CEO", "CTO"], "limit": 4, "detail": "short"},
    "people.search:name": {"companies": ["INFOBEYOND TECHNOLOGY LLC"], "titles": ["CEO"], "limit": 1},
    "people.search:homonym": {"companies": ["GALOIS, INC."], "titles": ["CEO", "Founder"], "limit": 2},
    "contact.phone:own": {"profile_url": "https://www.linkedin.com/in/jordan-rivera"},
}
if __name__ == "__main__":
    import sys
    payloads = {**PAYLOADS, **{k: v for k, v in OPTIONAL.items() if k in sys.argv[1:]}}
    raise SystemExit(main_for("apollo", ApolloAdapter, payloads, lambda s: bool(s.apollo_api_key), VERIFIED))
