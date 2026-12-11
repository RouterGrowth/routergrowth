"""Live Apollo adapter (2026-09-16): the Apollo.io people and company
database on the platform account.

  contact.find    → POST /people/match         name + company domain → work email
  person.enrich   → POST /people/match         email or LinkedIn URL → profile and role history
  company.enrich  → GET  /organizations/enrich domain → firmographics, funding, technologies
  company.funding → GET  /organizations/enrich domain → the same record read for its funding
                    events: every round with date, type, amount, investors and the news link.
                    Apollo counts government awards (an AFWERX grant, a DLA contract, an SBIR)
                    as events too, which a venture-only source does not carry.
  company.search  → POST /mixed_companies/search  a company name (+ location) → the companies on
                    file under it with their domain. One credit a page whatever the limit, so it
                    is the second route behind LinkedIn's per-company price on a short list. It
                    matches names, not topics: "marketing agency" finds companies called that.
  (contact.decision_maker is not routed here: role_finder.py, the first-party chain, calls
   decision_maker() below as its last resort: the free search, then one reveal of the most
   senior holder of a role at a domain.)
  people.search   → POST /mixed_people/api_search (free, masked rows; needs the master key)
                    then POST /people/bulk_match on the rows kept (1 credit each)
                    → named people with title, LinkedIn URL and work email"""

import re
import time
from datetime import datetime, timedelta, timezone

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json
from .links import company_domain

API_BASE = "https://api.apollo.io/api/v1"
TIMEOUT_S = 45

CREDIT_USD = 0.0

PLACEHOLDER_EMAIL = "email_not_unlocked"

ENDPOINTS: dict[str, list[str]] = {
    "contact.find": ["/people/match"],
    "person.enrich": ["/people/match"],
    "company.enrich": ["/organizations/enrich"],
    "company.funding": ["/organizations/enrich"],
    "company.search": ["/mixed_companies/search"],
    "people.search": ["/mixed_people/api_search", "/people/bulk_match"],
    "contact.phone": ["/people/match", "/webhook_result/{request_id}"],
}
PHONE_CREDITS = 8.0
PHONE_POLL_WAITS = (2, 3, 5, 10, 10, 15, 15)
PHONE_PENDING_KIND = "phone_reveal"
PHONE_PENDING_DAYS = 7
_PHONE_TYPES = {"mobile": "mobile", "work_direct": "direct", "other": "other", "home": "home"}
_PHONE_GROUPS = {"mobile_phone": "mobile", "direct_phone": "work_direct", "other_phone": "other", "home_phone": "home"}
PEOPLE_MAX = 25
PEOPLE_SEARCH_PAGE = 100
PEOPLE_MAX_NAMES = 3
_NAME_CHECK_SENIORITIES = ["owner", "founder", "c_suite", "partner", "vp", "head", "director"]
_LEGAL_WORDS = {"inc", "incorporated", "llc", "corp", "corporation", "co", "company", "ltd", "limited", "lp", "llp",
                "plc", "gmbh", "sa", "sas", "bv", "pty"}

CREDITS: dict[str, float] = {"contact.find": 1.0, "person.enrich": 1.0, "company.enrich": 1.0, "company.funding": 1.0,
                            "company.search": 1.0, "contact.phone": 1.0 + PHONE_CREDITS}

VERIFIED: set[str] = {"company.enrich", "contact.find", "person.enrich", "people.search", "company.funding",
                      "company.search", "contact.phone"}

PRICING: dict[str, dict[str, int]] = {
    cap: {"base": price(credits * CREDIT_USD), "per_result": 0} for cap, credits in CREDITS.items()
}
PRICING["people.search"] = {"base": 0, "per_result": price(CREDIT_USD)}
PREVIEW_PRICE = price(0.0)

_SENIORITIES = {"entry": ["entry"], "senior": ["senior"], "manager": ["manager"], "director": ["director", "head"],
                "vp": ["vp"], "cxo": ["c_suite"], "partner": ["partner"], "owner": ["owner", "founder"]}
_HEADCOUNT = {"1-10": "1,10", "11-50": "11,50", "51-200": "51,200", "201-500": "201,500", "501-1000": "501,1000",
              "1001-5000": "1001,5000", "5001-10000": "5001,10000", "10001+": "10001,1000000"}
_TITLE_FORMS = {"ceo": ["chief executive"], "cto": ["chief technology", "chief technical"],
                "cfo": ["chief financial"], "coo": ["chief operating"], "cmo": ["chief marketing"],
                "cro": ["chief revenue"], "cio": ["chief information"], "ciso": ["chief information security"],
                "cpo": ["chief product", "chief people"], "vp": ["vice president"], "svp": ["senior vice president"],
                "founder": ["co-founder", "cofounder"], "pi": ["principal investigator"]}

_EMAIL_STATUS = {"verified": "valid", "likely_to_engage": "valid", "extrapolated": "risky",
                 "unverified": "unknown", "unavailable": "invalid"}

_EMPLOYEE_RANGES = [(10, "1-10"), (50, "11-50"), (200, "51-200"), (500, "201-500"), (1000, "501-1000"),
                    (5000, "1001-5000"), (10000, "5001-10000")]


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower().lstrip("@")
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _employee_range(count) -> str:
    if count is None:
        return ""
    try:
        n = int(count)
    except (TypeError, ValueError):
        return ""
    for upper, label in _EMPLOYEE_RANGES:
        if n <= upper:
            return label
    return "10001+"


COMPANY_SEARCH_MAX = 100


def _found_companies(body: dict) -> list[dict]:
    rows = [*(body.get("organizations") or []), *(body.get("accounts") or [])]
    return [r for r in rows if isinstance(r, dict) and r.get("name")]


def _company_search_row(org: dict) -> dict:
    """Same keys as the LinkedIn route's rows, from what Apollo's search carries."""
    domain = org.get("primary_domain") or (_clean_domain(org["website_url"]) if org.get("website_url") else "")
    domain = company_domain(domain, org.get("website_url") or "", org.get("name") or "")
    linkedin = str(org.get("linkedin_url") or "").rstrip("/")
    return {"name": org.get("name") or "", "domain": domain, "website": org.get("website_url") or "",
            "linkedin_url": linkedin, "universal_name": linkedin.rsplit("/", 1)[-1] if "/company/" in linkedin else "",
            "tagline": "", "description": str(org.get("short_description") or "")[:2000],
            "industry": org.get("industry") or "", "type": "public" if org.get("publicly_traded_symbol") else "",
            "employee_range": _employee_range(org.get("estimated_num_employees")),
            "employee_count": org.get("estimated_num_employees"), "founded": org.get("founded_year"),
            "followers": None, "specialties": (org.get("keywords") or [])[:30],
            "location": _location(org), "phone": org.get("sanitized_phone") or org.get("phone") or "",
            "id": org.get("id") or ""}


def _is_preview(p: dict) -> bool:
    return str(p.get("detail") or "full").lower() == "short" and not _person_ids(p)


def _person_ids(p: dict) -> list[str]:
    ids = p.get("person_ids") or []
    return [str(i).strip() for i in ids if str(i).strip()] if isinstance(ids, list) else []


def _preview_row(row: dict, domain: str = "") -> dict:
    """A masked search row: enough to decide who is worth revealing. Apollo
    masks the company's domain too; `domain` is the one the caller searched,
    when the search named a single domain."""
    org = row.get("organization") or {}
    first, masked = row.get("first_name") or "", row.get("last_name_obfuscated") or ""
    return {"person_id": row.get("id") or "", "name": " ".join(x for x in (first, masked) if x), "first_name": first,
            "last_name_masked": masked, "current_title": row.get("title") or "", "current_company": org.get("name") or "",
            "company_domain": domain, "has_email": bool(row.get("has_email")), "linkedin_url": "", "email": ""}


def _people_limit(p: dict) -> int:
    try:
        return max(1, int(p.get("limit") or PEOPLE_MAX))
    except (TypeError, ValueError):
        return PEOPLE_MAX


def _domains(p: dict) -> list[str]:
    return [_clean_domain(d) for d in p.get("company_domains") or [] if str(d).strip()]


def _names(p: dict) -> list[str]:
    """Company names asked for (LinkedIn URLs are the LinkedIn route's)."""
    return [str(c).strip() for c in p.get("companies") or [] if str(c).strip() and "linkedin.com/" not in str(c).lower()]


def _company_key(name) -> str:
    """'GALOIS, INC.' and 'Galois Inc' are one name; 'Galois Labs' is another."""
    words = re.sub(r"\(.*?\)", " ", str(name or "").lower())
    words = re.sub(r"[^a-z0-9]+", " ", words.replace("&", " and ")).split()
    while len(words) > 1 and words[-1] in _LEGAL_WORDS:
        words.pop()
    return " ".join(words)


def _search_body(p: dict, company_name: str | None = None) -> dict:
    body: dict = {"page": 1, "per_page": PEOPLE_SEARCH_PAGE}
    if company_name is None:
        body["q_organization_domains_list"] = _domains(p)
    else:
        body["q_organization_name"] = _company_key(company_name)
    if p.get("titles"):
        body["person_titles"] = [str(x) for x in p["titles"]]
        body["include_similar_titles"] = True
    seniorities = list(dict.fromkeys(s for level in p.get("seniority") or [] for s in _SENIORITIES.get(level, [])))
    if seniorities:
        body["person_seniorities"] = seniorities
    if p.get("locations"):
        body["person_locations"] = [str(x) for x in p["locations"]]
    ranges = [_HEADCOUNT[h] for h in p.get("company_headcount") or [] if h in _HEADCOUNT]
    if ranges:
        body["organization_num_employees_ranges"] = ranges
    keywords = " ".join(str(x).strip() for x in [p.get("query"), *(p.get("industries") or [])] if x and str(x).strip())
    if keywords:
        body["q_keywords"] = keywords
    return body


def _words(s) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).split())


def _title_forms(titles: list) -> list[str]:
    forms = []
    for raw in titles or []:
        t = _words(raw)
        if t:
            forms += [t, *(_words(f) for f in _TITLE_FORMS.get(t, []))]
    return forms


def _title_matches(row_title: str, forms: list[str]) -> bool:
    """An asked title must appear as whole words, and a vice president is not a president."""
    title = _words(row_title)
    for f in forms:
        guard = r"(?<!vice )" if f == "president" else ""
        if re.search(rf"{guard}\b{re.escape(f)}\b", title):
            return True
    return False


def _single_company(asked: str, rows: list) -> str | None:
    """The one company on file under this name, as Apollo spells it; None when
    there is none or more than one (two spellings of one key are two companies)."""
    key = _company_key(asked)
    names = {(r.get("organization") or {}).get("name") for r in rows if isinstance(r, dict)}
    same = {n for n in names if n and _company_key(n) == key}
    return same.pop() if len(same) == 1 else None


def _keep_rows(p: dict, rows: list) -> list[dict]:
    rows = [r for r in rows if isinstance(r, dict) and r.get("id")]
    forms = _title_forms(p.get("titles") or [])
    if forms:
        rows = [r for r in rows if _title_matches(r.get("title"), forms)]
    return rows[:_people_limit(p)]


_DM_ROLES: dict[str, dict] = {
    "ceo": {"titles": ["CEO", "Founder", "Co-Founder", "Owner", "President", "Managing Director"],
            "exact": ["ceo", "chief executive", "founder", "co founder", "cofounder", "owner", "president",
                      "managing director", "managing partner", "general manager"], "words": []},
    "sales": {"titles": ["Chief Revenue Officer", "VP Sales", "Head of Sales", "Sales Director"],
              "exact": ["cro", "chief revenue", "chief sales", "chief commercial"],
              "words": ["sales", "revenue", "business development", "commercial"]},
    "marketing": {"titles": ["CMO", "VP Marketing", "Head of Marketing", "Marketing Director"],
                  "exact": ["cmo", "chief marketing", "chief growth"], "words": ["marketing", "growth", "brand", "demand generation"]},
    "engineering": {"titles": ["CTO", "VP Engineering", "Head of Engineering", "Engineering Director"],
                    "exact": ["cto", "chief technology", "chief technical"],
                    "words": ["engineering", "technology", "software", "development", "r d"]},
    "finance": {"titles": ["CFO", "VP Finance", "Head of Finance", "Finance Director", "Controller"],
                "exact": ["cfo", "chief financial", "chief accounting", "controller", "treasurer"],
                "words": ["finance", "financial", "accounting"]},
    "hr": {"titles": ["Chief People Officer", "VP People", "Head of HR", "HR Director"],
           "exact": ["chro", "chief people", "chief human resources", "chief talent"],
           "words": ["hr", "human resources", "people", "talent"]},
    "it": {"titles": ["CIO", "VP IT", "Head of IT", "IT Director"],
           "exact": ["cio", "ciso", "chief information"],
           "words": ["it", "information technology", "information systems", "infrastructure", "security"]},
    "logistics": {"titles": ["VP Logistics", "Head of Logistics", "Supply Chain Director", "Logistics Director"],
                  "exact": ["chief supply chain", "chief logistics"],
                  "words": ["logistics", "supply chain", "fulfillment", "warehouse", "transportation"]},
    "operations": {"titles": ["COO", "VP Operations", "Head of Operations", "Operations Director"],
                   "exact": ["coo", "chief operating", "chief operations", "chief administrative"],
                   "words": ["operations", "administration"]},
    "buyer": {"titles": ["Chief Procurement Officer", "VP Procurement", "Head of Procurement", "Purchasing Director"],
              "exact": ["chief procurement", "chief purchasing"],
              "words": ["procurement", "purchasing", "sourcing"]},
}
DM_DEFAULT_ROLE = "ceo"
_DM_SENIOR = [("chief", 1), ("senior vice president", 2), ("executive vice president", 2), ("svp", 2), ("evp", 2),
              ("vice president", 3), ("vp", 3), ("head", 4), ("director", 5)]
_DM_SENIORITIES = ["owner", "founder", "c_suite", "partner", "vp", "head", "director"]
_DM_NOT = ("assistant", "intern", "product owner", "former", "retired")


def _dm_role(p: dict) -> str:
    return str(p.get("role") or DM_DEFAULT_ROLE).strip().lower()


def _has(title: str, form: str) -> bool:
    guard = r"(?<!vice )" if form == "president" else ""
    return bool(re.search(rf"{guard}\b{re.escape(form)}\b", title))


def _dm_rank(role: str, row_title) -> int | None:
    """How well a title holds a role, lower is better; None when it does not."""
    rules, title = _DM_ROLES[role], _words(row_title)
    if not title or any(_has(title, w) for w in _DM_NOT):
        return None
    for i, form in enumerate(rules["exact"]):
        if _has(title, form):
            return i if role == "ceo" else 0
    if any(_has(title, w) for w in rules["words"]):
        for form, rank in _DM_SENIOR:
            if _has(title, form):
                return rank * 10
    return None


def _dm_search_body(p: dict) -> dict:
    return {"page": 1, "per_page": PEOPLE_SEARCH_PAGE, "q_organization_domains_list": [_clean_domain(p["company_domain"])],
            "person_titles": _DM_ROLES[_dm_role(p)]["titles"], "include_similar_titles": True,
            "person_seniorities": _DM_SENIORITIES}


def _dm_pick(role: str, rows: list) -> tuple[dict | None, int]:
    """The one row worth a credit: the best title among the people Apollo holds an email for. A row
    marked has_email false is never revealed, since the credit would buy a name without an address."""
    ranked = [(rank, i, r) for i, r in enumerate(rows) if isinstance(r, dict) and r.get("id")
              and (rank := _dm_rank(role, r.get("title"))) is not None]
    with_email = sorted(x for x in ranked if x[2].get("has_email") is not False)
    return (with_email[0][2] if with_email else None), len(ranked)


def _person_row(person: dict) -> dict:
    """Same keys as the LinkedIn route's rows, plus the email Apollo already holds."""
    org = person.get("organization") or {}
    raw = str(person.get("email_status") or "").lower()
    return {"name": person.get("name") or " ".join(x for x in (person.get("first_name"), person.get("last_name")) if x),
            "first_name": person.get("first_name") or "", "last_name": person.get("last_name") or "",
            "headline": person.get("headline") or "", "location": _location(person),
            "current_title": person.get("title") or "",
            "current_company": org.get("name") or person.get("organization_name") or "",
            "company_domain": org.get("primary_domain") or "",
            "linkedin_url": person.get("linkedin_url") or "",
            "email": _usable_email(person), "email_status": _EMAIL_STATUS.get(raw, raw) if _usable_email(person) else "",
            "seniority": person.get("seniority") or ""}


def _body(capability: str, p: dict) -> dict:
    """The request Apollo gets: a JSON body for people/match, query params for organizations/enrich."""
    if capability == "company.search":
        try:
            limit = max(1, min(int(p.get("limit") or 10), COMPANY_SEARCH_MAX))
        except (TypeError, ValueError):
            limit = 10
        body = {"q_organization_name": str(p["query"]).strip(), "page": 1, "per_page": limit}
        if p.get("location"):
            body["organization_locations"] = [str(p["location"]).strip()]
        ranges = [_HEADCOUNT[h] for h in p.get("headcount") or [] if h in _HEADCOUNT]
        if ranges:
            body["organization_num_employees_ranges"] = ranges
        industries = [str(x).strip() for x in p.get("industries") or [] if str(x).strip()]
        if industries:
            body["q_organization_keyword_tags"] = industries
        return body
    if capability == "contact.find":
        return {"first_name": str(p["first_name"]).strip(), "last_name": str(p["last_name"]).strip(),
                "domain": _clean_domain(p["company_domain"]),
                "reveal_personal_emails": False, "reveal_phone_number": False}
    if capability in ("person.enrich", "contact.phone"):
        body = {"reveal_personal_emails": False, "reveal_phone_number": False}
        if capability == "contact.phone":
            body = {"reveal_personal_emails": False, "reveal_phone_number": True, "poll_only": True}
        if p.get("email"):
            body["email"] = str(p["email"]).strip().lower()
        if p.get("profile_url"):
            body["linkedin_url"] = str(p["profile_url"]).strip()
        return body
    return {"domain": _clean_domain(p["domain"])}


def _matched(person: dict) -> bool:
    """Apollo found the person (and spent a credit on demographics)."""
    if not person:
        return False
    if (person.get("match_confidence") or "") == "none":
        return False
    return bool(person.get("id") or person.get("name") or person.get("first_name"))


def _phones(result: dict) -> list[dict]:
    """The numbers a phone reveal returned, best first: a mobile, then a
    direct line. The switchboard and numbers Apollo marks invalid are dropped."""
    inner = result.get("webhook_result") if isinstance(result.get("webhook_result"), dict) else result
    found = []
    for person in inner.get("people") or []:
        if not isinstance(person, dict):
            continue
        rows = [(n.get("type_cd"), n) for n in person.get("phone_numbers") or [] if isinstance(n, dict)]
        rows += [(kind, n) for key, kind in _PHONE_GROUPS.items() for n in person.get(key) or [] if isinstance(n, dict)]
        for kind, n in rows:
            number = str(n.get("sanitized_number") or n.get("raw_number") or "").strip()
            if not number or kind not in _PHONE_TYPES or "invalid" in str(n.get("status_cd") or "").lower():
                continue
            found.append({"phone": number, "type": _PHONE_TYPES[kind], "confidence": n.get("confidence_cd") or "",
                          "do_not_call": n.get("dnc_status_cd") == "found"})
    order = list(_PHONE_TYPES.values())
    return sorted(found, key=lambda n: order.index(n["type"]))


def _amount(raw) -> float | None:
    """'18M', '900K', '1.8M' or a number → dollars."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    m = re.fullmatch(r"\s*\$?\s*([0-9][0-9,]*\.?[0-9]*)\s*([KMB])?\s*", str(raw), re.I)
    if not m:
        return None
    return float(m.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[(m.group(2) or "").upper()]


def _funding_rounds(org: dict) -> list[dict]:
    """Apollo's funding_events, newest first, in the capability's round shape."""
    rounds = []
    for e in org.get("funding_events") or []:
        if not isinstance(e, dict):
            continue
        investors = [x.strip() for x in str(e.get("investors") or "").split(",") if x.strip()]
        rounds.append({"type": e.get("type") or "", "amount": _amount(e.get("amount")),
                       "currency": e.get("currency") or "", "date": str(e.get("date") or "")[:10],
                       "investors": investors, "news_url": e.get("news_url") or ""})
    return sorted(rounds, key=lambda r: r["date"], reverse=True)


def _other_company(person: dict, asked: str) -> str:
    """The domain of an email /people/match returned at a company other than
    the one asked for, else "". Apollo matches the name to the person's
    current employer, so a domain is no filter: production 2026-10-20 to 28
    returned joe@example-sales.com for example-advisors.com and an
    autism-services supervisor for empowch.com, both charged as found."""
    domain = _usable_email(person).rsplit("@", 1)[-1]
    if not asked or not domain:
        return ""
    if domain == asked or domain.endswith("." + asked) or asked.endswith("." + domain):
        return ""
    return domain


def _revealed(body: dict) -> list[dict]:
    """The bulk_match rows Apollo actually matched (and spent a credit on)."""
    return [m for m in (body.get("matches") or []) if isinstance(m, dict) and _matched(m)]


def _usable_email(person: dict) -> str:
    email = str(person.get("email") or "").strip().lower()
    return email if "@" in email and not email.startswith(PLACEHOLDER_EMAIL) else ""


def _error_detail(body: dict) -> str:
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        first = errors[0]
        return str(first.get("message") or first.get("detail") or first if isinstance(first, dict) else first)[:200]
    return str(body.get("error") or body.get("message") or body.get("error_message") or "")[:200]


def _location(obj: dict) -> str:
    parts = [obj.get("city"), obj.get("state"), obj.get("country")]
    return ", ".join(str(x) for x in parts if x)


def _role_history(person: dict) -> list[dict]:
    out = []
    for h in person.get("employment_history") or []:
        if not isinstance(h, dict):
            continue
        out.append({"title": h.get("title") or "", "company": h.get("organization_name") or "",
                    "start_date": h.get("start_date") or "", "end_date": h.get("end_date") or "",
                    "current": bool(h.get("current"))})
    return out


def _reveal_key(payload: dict) -> str:
    """Who a phone reveal is for, as the resources name: the email, else the LinkedIn slug."""
    if payload.get("email"):
        return "email:" + str(payload["email"]).strip().lower()
    url = str(payload.get("profile_url") or "").strip().lower().split("?")[0].rstrip("/")
    return "linkedin:" + url.rsplit("/in/", 1)[-1] if "/in/" in url else ""


def _fresh(meta: dict) -> bool:
    try:
        at = datetime.fromisoformat(str(meta.get("at")))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - at < timedelta(days=PHONE_PENDING_DAYS)


class ApolloAdapter:
    provider_slug = "apollo"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS and capability != "contact.decision_maker":
            raise err("provider_not_available", f"apollo does not serve {capability}.")
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability == "contact.decision_maker":
            if _dm_role(payload) not in _DM_ROLES:
                raise err("invalid_request", f"role must be one of: {', '.join(_DM_ROLES)}.", {"roles": list(_DM_ROLES)})
            if "." not in _clean_domain(payload["company_domain"]):
                raise err("invalid_request", "company_domain must be a domain, e.g. stripe.com.")
            return payload
        if capability == "people.search" and _person_ids(payload):
            if len(_person_ids(payload)) > PEOPLE_MAX:
                raise err("invalid_request", f"person_ids takes up to {PEOPLE_MAX} ids a call.")
            return payload
        if capability == "people.search":
            if not _domains(payload) and not _names(payload):
                raise err("provider_not_available",
                          "apollo searches the people of known companies; pass company_domains or company names. "
                          "Discover and qualify companies first, or use provider=auto for broad people discovery "
                          "with a budget covering another eligible route.")
            if not _domains(payload) and len(_names(payload)) > PEOPLE_MAX_NAMES:
                raise err("provider_not_available",
                          f"apollo takes up to {PEOPLE_MAX_NAMES} company names a call; pass company_domains for more.")
            if _people_limit(payload) > PEOPLE_MAX:
                raise err("provider_not_available",
                          f"apollo reveals up to {PEOPLE_MAX} people a call; longer lists run on the LinkedIn route.")
        if capability in ("person.enrich", "contact.phone"):
            if not payload.get("email") and not payload.get("profile_url"):
                raise err("provider_not_available",
                          "apollo finds a person from an email or a LinkedIn profile_url; neither given.")
            if payload.get("email") and "@" not in str(payload["email"]):
                raise err("invalid_request", "email must contain an @.")
            if payload.get("profile_url") and "linkedin.com/" not in str(payload["profile_url"]).lower():
                raise err("invalid_request", "profile_url must be a LinkedIn profile URL.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        if capability == "people.search" and _is_preview(payload):
            return Quote(price_micro=PREVIEW_PRICE)
        if capability == "people.search":
            n = len(_person_ids(payload)) or min(_people_limit(payload), PEOPLE_MAX)
            return Quote(price_micro=PRICING[capability]["per_result"] * n)
        pricing = PRICING.get(capability)
        return Quote(price_micro=pricing["base"] if pricing else self.price_micro)

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """List price of what came back, when it is less than the quote: a
        search asked for 4 leaders that finds 1 charges 1."""
        if capability != "people.search" or response.payload.get("preview"):
            return None
        return PRICING[capability]["per_result"] * len(_revealed(response.payload))

    def _people_search(self, payload: dict, headers: dict, started: float) -> RawProviderResponse:
        search_url = f"{API_BASE}{ENDPOINTS['people.search'][0]}"
        elapsed = lambda: int((time.monotonic() - started) * 1000)
        rows, total, skipped = [], 0, []
        picked = _person_ids(payload)
        for name in ([] if picked else [None] if _domains(payload) else _names(payload)):
            if name is not None:
                check = httpx.post(search_url, headers=headers, timeout=TIMEOUT_S,
                                   json={"q_organization_name": _company_key(name), "page": 1,
                                         "per_page": PEOPLE_SEARCH_PAGE,
                                         "person_seniorities": _NAME_CHECK_SENIORITIES})
                if check.status_code >= 400:
                    return RawProviderResponse(check.status_code, parse_json(check), elapsed())
                org_name = _single_company(name, parse_json(check).get("people") or [])
                if org_name is None:
                    skipped.append(name)
                    continue
            r = httpx.post(search_url, json=_search_body(payload, name), headers=headers, timeout=TIMEOUT_S)
            found = parse_json(r)
            if r.status_code >= 400:
                return RawProviderResponse(r.status_code, found, elapsed())
            total += found.get("total_entries") or 0
            rows += [row for row in found.get("people") or [] if isinstance(row, dict)
                     and (name is None or (row.get("organization") or {}).get("name") == org_name)]
        keep = [{"id": i} for i in picked] if picked else _keep_rows(payload, rows)
        out = {"search_total": total, "search_rows": len(rows), "kept": len(keep), "names_not_unique": skipped,
               "matches": [], "credits_consumed": 0}
        if _is_preview(payload):
            asked = _domains(payload)
            return RawProviderResponse(200, {**out, "preview": True, "rows": keep,
                                             "asked_domain": asked[0] if len(asked) == 1 else ""}, elapsed())
        for i in range(0, len(keep), 10):
            b = httpx.post(f"{API_BASE}{ENDPOINTS['people.search'][1]}",
                           json={"details": [{"id": row["id"]} for row in keep[i:i + 10]],
                                 "reveal_personal_emails": False, "reveal_phone_number": False},
                           headers=headers, timeout=TIMEOUT_S)
            body = parse_json(b)
            if b.status_code >= 400:
                if out["matches"]:
                    break
                return RawProviderResponse(b.status_code, body, int((time.monotonic() - started) * 1000))
            out["matches"] += [m for m in body.get("matches") or [] if isinstance(m, dict)]
            out["credits_consumed"] += body.get("credits_consumed") or 0
        return RawProviderResponse(200, out, int((time.monotonic() - started) * 1000))

    def _phone(self, payload: dict, headers: dict, started: float) -> RawProviderResponse:
        """Match the person and ask for their numbers, then read the reveal
        until Apollo has it. A reveal still pending after the last wait ends
        as a timeout, so the waterfall moves on instead of holding the run, and
        its request_id is kept: the next lookup of the same person reads that
        reveal first, free, instead of paying for a new match."""
        elapsed = lambda: int((time.monotonic() - started) * 1000)
        res, key = (getattr(self, "context", None) or {}).get("resources"), _reveal_key(payload)
        kept = res.get(PHONE_PENDING_KIND, key) if res and key else None
        if kept and _fresh(kept["meta"]):
            body = {"person": kept["meta"].get("person") or {}, "request_id": kept["external_id"], "_resumed": True}
            p = httpx.get(f"{API_BASE}/webhook_result/{kept['external_id']}", headers=headers, timeout=TIMEOUT_S)
            result = parse_json(p)
            if p.status_code == 404 and result.get("error_code") == "result_pending":
                return self._read_reveal(body, headers, elapsed, res, key)
            if p.status_code < 400:
                res.delete(PHONE_PENDING_KIND, key)
                return RawProviderResponse(200, {**body, "_phone": result}, elapsed())
            res.delete(PHONE_PENDING_KIND, key)
        elif kept:
            res.delete(PHONE_PENDING_KIND, key)
        r = httpx.post(f"{API_BASE}{ENDPOINTS['contact.phone'][0]}", json=_body("contact.phone", payload),
                       headers={**headers, "Content-Type": "application/json"}, timeout=TIMEOUT_S)
        body = parse_json(r)
        if r.status_code >= 400 or not _matched(body.get("person") or {}) or body.get("request_id") in (None, ""):
            return RawProviderResponse(r.status_code, body, elapsed())
        return self._read_reveal(body, headers, elapsed, res, key)

    def _read_reveal(self, body: dict, headers: dict, elapsed, res, key: str) -> RawProviderResponse:
        """Read GET /webhook_result/{request_id} on PHONE_POLL_WAITS until the
        numbers are there; still pending at the end keeps the request_id."""
        for wait in PHONE_POLL_WAITS:
            time.sleep(wait)
            p = httpx.get(f"{API_BASE}/webhook_result/{body['request_id']}", headers=headers, timeout=TIMEOUT_S)
            result = parse_json(p)
            if p.status_code == 404 and result.get("error_code") == "result_pending":
                continue
            if res and key:
                res.delete(PHONE_PENDING_KIND, key)
            if p.status_code >= 400:
                return RawProviderResponse(p.status_code, {**result, "_matched": not body.get("_resumed")}, elapsed())
            return RawProviderResponse(200, {**body, "_phone": result}, elapsed())
        if res and key:
            if hasattr(res, "prune"):
                res.prune(PHONE_PENDING_KIND, timedelta(days=PHONE_PENDING_DAYS))
            person = body.get("person") or {}
            res.put(PHONE_PENDING_KIND, key, str(body["request_id"]),
                    {"at": datetime.now(timezone.utc).isoformat(),
                     "person": {k: person.get(k) for k in ("id", "name", "linkedin_url") if person.get(k)}})
        return RawProviderResponse(408, {"error": "apollo phone reveal still processing", "request_id": body["request_id"],
                                         "_matched": not body.get("_resumed"), "_pending": True}, elapsed())

    def _decision_maker(self, payload: dict, headers: dict, started: float) -> RawProviderResponse:
        """A free search of the senior people at the domain, then one reveal (1 credit) of the best
        title Apollo holds an email for. Nobody fitting, or nobody with an email, spends nothing."""
        elapsed = lambda: int((time.monotonic() - started) * 1000)
        role, domain = _dm_role(payload), _clean_domain(payload["company_domain"])
        r = httpx.post(f"{API_BASE}{ENDPOINTS['people.search'][0]}", json=_dm_search_body(payload),
                       headers=headers, timeout=TIMEOUT_S)
        found = parse_json(r)
        if r.status_code >= 400:
            return RawProviderResponse(r.status_code, found, elapsed())
        rows = [row for row in found.get("people") or [] if isinstance(row, dict)]
        pick, holders = _dm_pick(role, rows)
        out = {"_role": role, "_asked_domain": domain, "search_rows": len(rows), "role_holders": holders,
               "matches": [], "credits_consumed": 0}
        if pick is None:
            return RawProviderResponse(200, out, elapsed())
        b = httpx.post(f"{API_BASE}{ENDPOINTS['people.search'][1]}",
                       json={"details": [{"id": pick["id"]}], "reveal_personal_emails": False,
                             "reveal_phone_number": False}, headers=headers, timeout=TIMEOUT_S)
        body = parse_json(b)
        if b.status_code >= 400:
            return RawProviderResponse(b.status_code, body, elapsed())
        out["matches"] = [m for m in body.get("matches") or [] if isinstance(m, dict)]
        out["credits_consumed"] = body.get("credits_consumed") or 0
        return RawProviderResponse(200, out, elapsed())

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        headers = {"x-api-key": get_settings().apollo_api_key, "Accept": "application/json",
                   "Cache-Control": "no-cache"}
        try:
            if capability == "contact.decision_maker":
                return self._decision_maker(payload, {**headers, "Content-Type": "application/json"}, started)
            url = f"{API_BASE}{ENDPOINTS[capability][0]}"
            if capability == "people.search":
                return self._people_search(payload, {**headers, "Content-Type": "application/json"}, started)
            if capability == "contact.phone":
                return self._phone(payload, headers, started)
            body = _body(capability, payload)
            if capability in ("company.enrich", "company.funding"):
                r = httpx.get(url, params=body, headers=headers, timeout=TIMEOUT_S)
            else:
                r = httpx.post(url, json=body, headers={**headers, "Content-Type": "application/json"},
                               timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "apollo timed out"}, int((time.monotonic() - started) * 1000))
        out = parse_json(r)
        if capability == "contact.find" and isinstance(out, dict):
            out = {**out, "_asked_domain": body["domain"]}
        return RawProviderResponse(r.status_code, out, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = _error_detail(body)
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no result")
        if code == 408:
            if body.get("_pending"):
                return Outcome("provider_timeout", billable=False,
                               detail="apollo is still revealing this number; a retry for the same person within "
                                      f"{PHONE_PENDING_DAYS} days reads it without a new match")
            return Outcome("provider_timeout", billable=False, detail="apollo timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="apollo rate limit reached")
        if code in (401, 403) or code == 402:
            if code == 402 or "credit" in detail.lower():
                return Outcome("provider_error", billable=False, detail="apollo account is out of credits")
            return Outcome("provider_error", billable=False, detail="apollo rejected the platform credentials")
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"apollo HTTP {code}: {detail}")
        if capability == "contact.decision_maker":
            revealed = _revealed(body)
            if revealed and _usable_email(revealed[0]):
                return Outcome("succeeded", billable=True)
            where = body.get("_asked_domain") or "this domain"
            if not body.get("role_holders"):
                why = f"apollo holds nobody senior in {body.get('_role') or 'this role'} at {where}"
            else:
                why = f"apollo holds no work email for the {body.get('_role') or 'role'} people at {where}"
            return Outcome("no_match", billable=False, detail=why)
        if capability == "people.search" and body.get("preview"):
            return Outcome("succeeded", billable=True) if body.get("rows") else no_match
        if capability == "people.search":
            return Outcome("succeeded", billable=True) if _revealed(body) else no_match
        if capability == "contact.find":
            person = body.get("person") or {}
            other = _other_company(person, body.get("_asked_domain") or "")
            if other:
                return Outcome("no_match", billable=False,
                               detail=f"apollo matched the name at {other}, not {body['_asked_domain']}")
            return Outcome("succeeded", billable=True) if _usable_email(person) else no_match
        if capability == "contact.phone":
            reveal = body.get("_phone") or {}
            inner = reveal.get("webhook_result") if isinstance(reveal.get("webhook_result"), dict) else reveal
            if _phones(reveal):
                return Outcome("succeeded", billable=True)
            if inner.get("status") == "failed":
                return Outcome("provider_error", billable=False, detail="apollo could not complete the phone reveal")
            return Outcome("no_match", billable=False, detail="no mobile or direct number on file")
        if capability == "person.enrich":
            return Outcome("succeeded", billable=True) if _matched(body.get("person") or {}) else no_match
        if capability == "company.enrich":
            org = body.get("organization") or {}
            return Outcome("succeeded", billable=True) if org.get("name") or org.get("primary_domain") else no_match
        if capability == "company.search":
            return Outcome("succeeded", billable=True) if _found_companies(body) else no_match
        if capability == "company.funding":
            org = body.get("organization") or {}
            return Outcome("succeeded", billable=True) if _funding_rounds(org) or org.get("total_funding") else no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if capability == "contact.phone":
            body = response.payload
            reveal = body.get("_phone") or {}
            inner = reveal.get("webhook_result") if isinstance(reveal.get("webhook_result"), dict) else reveal
            matched = body.get("_matched") or (response.status_code < 400 and not body.get("_resumed")
                                               and _matched(body.get("person") or {}))
            spent = inner.get("credits_consumed")
            if spent is None:
                spent = PHONE_CREDITS if _phones(reveal) else 0
            return round(((1.0 if matched else 0.0) + float(spent)) * CREDIT_USD * 1_000_000), "estimated"
        if response.status_code >= 400:
            return 0, "estimated"
        if capability == "people.search" and response.payload.get("preview"):
            return 0, "estimated"
        if capability in ("people.search", "contact.decision_maker"):
            credits = response.payload.get("credits_consumed") or len(_revealed(response.payload))
            return round(float(credits) * CREDIT_USD * 1_000_000), "estimated"
        credit = round(CREDITS[capability] * CREDIT_USD * 1_000_000)
        if capability == "company.search":
            return (credit if _found_companies(response.payload) else 0), "estimated"
        if capability in ("company.enrich", "company.funding"):
            return (credit if response.payload.get("organization") else 0), "estimated"
        return (credit if _matched(response.payload.get("person") or {}) else 0), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        body = response.payload
        if capability == "people.search" and body.get("preview"):
            people = [_preview_row(r, body.get("asked_domain") or "") for r in body.get("rows") or []]
            return {"people": people, "provider_items": len(people), "preview": True,
                    "note": "Masked preview: nobody was revealed. Pass the person_id values you want as person_ids to "
                            "get full names, LinkedIn URLs and work emails, one charge per person."}
        if capability == "people.search":
            people = [_person_row(m) for m in _revealed(body)]
            return {"people": people, "provider_items": len(people)}
        if capability == "contact.decision_maker":
            person = (_revealed(body) or [{}])[0]
            org = person.get("organization") or {}
            raw = str(person.get("email_status") or "").lower()
            email = _usable_email(person)
            return {
                "email": email,
                "status": (_EMAIL_STATUS.get(raw, raw) or "unknown") if email else "",
                "role": body.get("_role") or "",
                "person": {"first_name": person.get("first_name") or "", "last_name": person.get("last_name") or "",
                           "full_name": person.get("name") or "", "position": person.get("title") or "",
                           "linkedin_url": person.get("linkedin_url") or ""},
                "company": {"domain": org.get("primary_domain") or body.get("_asked_domain") or "",
                            "name": org.get("name") or person.get("organization_name") or ""},
                "mx_provider": "",
            }
        if capability == "company.search":
            rows = [_company_search_row(o) for o in _found_companies(body)]
            return {"companies": rows, "provider_items": len(rows)}
        if capability == "contact.phone":
            person = body.get("person") or {}
            numbers = _phones(body.get("_phone") or {})
            best = numbers[0] if numbers else {"phone": "", "type": "", "confidence": "", "do_not_call": False}
            return {**best, "profile_url": person.get("linkedin_url") or "",
                    "other_phones": [{"phone": n["phone"], "type": n["type"]} for n in numbers[1:]]}
        if capability == "contact.find":
            person = body.get("person") or {}
            org = person.get("organization") or {}
            raw = str(person.get("email_status") or "").lower()
            return {
                "email": _usable_email(person),
                "status": _EMAIL_STATUS.get(raw, raw) or "unknown",
                "provider_status": raw,
                "match_confidence": person.get("match_confidence") or "",
                "person": {"first_name": person.get("first_name") or "", "last_name": person.get("last_name") or "",
                           "position": person.get("title") or "", "headline": person.get("headline") or "",
                           "linkedin_url": person.get("linkedin_url") or "", "location": _location(person)},
                "company": {"name": org.get("name") or person.get("organization_name") or "",
                            "domain": org.get("primary_domain") or "", "industry": org.get("industry") or "",
                            "size": _employee_range(org.get("estimated_num_employees")),
                            "profile_url": org.get("linkedin_url") or ""},
            }
        if capability == "person.enrich":
            person = body.get("person") or {}
            org = person.get("organization") or {}
            raw = str(person.get("email_status") or "").lower()
            return {
                "person": {"full_name": person.get("name") or "", "first_name": person.get("first_name") or "",
                           "last_name": person.get("last_name") or "", "email": _usable_email(person),
                           "email_status": _EMAIL_STATUS.get(raw, raw),
                           "headline": person.get("headline") or "", "title": person.get("title") or "",
                           "seniority": person.get("seniority") or "", "departments": person.get("departments") or [],
                           "location": _location(person), "linkedin_url": person.get("linkedin_url") or "",
                           "photo_url": person.get("photo_url") or "", "id": person.get("id") or ""},
                "role_history": _role_history(person),
                "company": {"name": org.get("name") or person.get("organization_name") or "",
                            "domain": org.get("primary_domain") or "", "industry": org.get("industry") or "",
                            "employee_count": org.get("estimated_num_employees"),
                            "profile_url": org.get("linkedin_url") or "", "website": org.get("website_url") or ""},
            }
        org = body.get("organization") or {}
        if capability == "company.funding":
            rounds = _funding_rounds(org)
            latest = rounds[0] if rounds else {}
            return {
                "company": {"name": org.get("name") or "", "domain": org.get("primary_domain") or "",
                            "founded": org.get("founded_year"),
                            "location": {"city": org.get("city") or "", "state": org.get("state") or "",
                                         "country": org.get("country") or ""},
                            "ownership": "public" if org.get("publicly_traded_symbol") else "", "followers": None},
                "total_funding": _amount(org.get("total_funding")), "revenue": _amount(org.get("annual_revenue")),
                "latest_round": {"type": latest.get("type") or org.get("latest_funding_stage") or "",
                                 "amount": latest.get("amount"),
                                 "date": latest.get("date") or str(org.get("latest_funding_round_date") or "")[:10]},
                "funding_rounds": rounds,
                "investors": sorted({i for r in rounds for i in r["investors"]}),
                "lead_investors": [], "ceo": {}, "competitors": [],
            }
        funding = org.get("total_funding_printed") or ""
        if org.get("latest_funding_stage"):
            funding = f"{funding} ({org['latest_funding_stage']})".strip()
        return {
            "company": {"name": org.get("name") or "", "domain": org.get("primary_domain") or "",
                        "description": org.get("short_description") or "",
                        "profile_url": org.get("linkedin_url") or "", "logo_url": org.get("logo_url") or "",
                        "website": org.get("website_url") or "", "id": org.get("id") or ""},
            "industry": org.get("industry") or "",
            "employee_range": _employee_range(org.get("estimated_num_employees")),
            "employee_count": org.get("estimated_num_employees"),
            "founded": org.get("founded_year"),
            "location": {"city": org.get("city") or "", "state": org.get("state") or "",
                         "country": org.get("country") or ""},
            "revenue": org.get("annual_revenue_printed") or "",
            "funding": funding,
            "funding_rounds": _funding_rounds(org)[:10],
            "phone": (org.get("primary_phone") or {}).get("sanitized_number") or org.get("phone") or "",
            "naics_codes": org.get("naics_codes") or [], "sic_codes": org.get("sic_codes") or [],
            "departments": {k: v for k, v in (org.get("departmental_head_count") or {}).items() if v},
            "technologies": (org.get("technology_names") or [])[:50],
            "specialties": (org.get("keywords") or [])[:30],
            "competitors": [],
            "headcount_growth": {"6m": org.get("organization_headcount_six_month_growth"),
                                 "12m": org.get("organization_headcount_twelve_month_growth"),
                                 "24m": org.get("organization_headcount_twenty_four_month_growth")},
        }
