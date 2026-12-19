"""Live DataForB2B adapter (2026-12-19): a people and company database with
search, enrichment, contact data and post and job signals behind one key.

  people.search        → POST /search/people          filters → profiles, 1 record a row
  company.search       → POST /search/companies       keyword and filters → companies, 1 record a row
  company.enrich       → POST /search/companies       domain = the asked domain, first row
                         POST /enrich/company         when a LinkedIn company page is given
  company.technologies → POST /search/companies       the same row's detected tools
  company.funding      → POST /search/companies       the same row's funding summary
  person.enrich        → POST /enrich/profile         LinkedIn profile URL → full profile
                         POST /enrich/reverse-email   work email → the profile behind it
  contact.find         → POST /search/companies       domain → company ids
                         POST /search/people          first and last name at those companies
                         POST /enrich/profile         that profile's work email on the domain
  contact.phone        → POST /enrich/profile         LinkedIn profile URL → phone (contact credits)
  company.jobs         → POST /search/jobs            LinkedIn job index by company name, title, place
  social.search        → POST /search/posts           keyword on LinkedIn or X
  social.posts         → POST /search/posts           one LinkedIn member's own posts
  social.comments      → POST /search/posts           comments on one LinkedIn or X post URL

Every miss is free on the provider's side: an empty search, a 404 and a
lookup that finds no email or phone charge nothing. contact.find runs three
calls, and the first two are charged when they find a row even if the last
one then finds no email. credits_used in each answer counts records; personal
emails and phones are paid from a separate contact-credit balance it leaves out."""

import time
from datetime import datetime, timezone

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json
from .links import company_domain

API_BASE = "https://api.dataforb2b.ai"
TIMEOUT_S = 60
CONTACT_TIMEOUT_S = 180

RECORD_USD = 0.0
PHONE_USD = 0.0

ENDPOINTS: dict[str, list[str]] = {
    "people.search": ["/search/people"],
    "company.search": ["/search/companies"],
    "company.enrich": ["/search/companies", "/enrich/company"],
    "company.technologies": ["/search/companies"],
    "company.funding": ["/search/companies"],
    "person.enrich": ["/enrich/profile", "/enrich/reverse-email"],
    "contact.find": ["/search/companies", "/search/people", "/enrich/profile"],
    "contact.phone": ["/enrich/profile"],
    "company.jobs": ["/search/jobs"],
    "social.search": ["/search/posts"],
    "social.posts": ["/search/posts"],
    "social.comments": ["/search/posts"],
}
PLATFORMS: dict[str, list[str]] = {
    "social.search": ["linkedin", "x"],
    "social.posts": ["linkedin"],
    "social.comments": ["linkedin", "x"],
}
VERIFIED: set[str] = set()

# Records charged per row returned, from the provider's documented rates.
ROW_RECORDS: dict[str, float] = {"people.search": 1, "company.search": 1, "company.jobs": 0.25,
                                 "social.search": 3, "social.posts": 3, "social.comments": 2}
SEARCHES = set(ROW_RECORDS)
LIMITS = {"people.search": 25, "company.search": 10, "company.jobs": 20,
          "social.search": 5, "social.posts": 5, "social.comments": 5}
MAX_ROWS = {"people.search": 5000, "company.search": 1000, "company.jobs": 100,
            "social.search": 100, "social.posts": 100, "social.comments": 1000}

PRICING: dict[str, dict[str, int]] = {
    **{cap: {"base": 0, "per_result": per_result(records * RECORD_USD)} for cap, records in ROW_RECORDS.items()},
    "company.enrich": {"base": price(RECORD_USD), "per_result": 0},
    "company.technologies": {"base": price(RECORD_USD), "per_result": 0},
    "company.funding": {"base": price(RECORD_USD), "per_result": 0},
    "person.enrich": {"base": price(RECORD_USD), "per_result": 0},
    "contact.find": {"base": price(3 * RECORD_USD), "per_result": 0},
    "contact.phone": {"base": price(PHONE_USD), "per_result": 0},
}

# RouterGrowth's 1-10 bucket is the provider's 2-10 (the provider has no 1-10 bucket).
_PEOPLE_SIZES = {"1-10": "2-10", "11-50": "11-50", "51-200": "51-200", "201-500": "201-500",
                 "501-1000": "501-1000", "1001-5000": "1001-5000", "5001-10000": "5001-10000", "10001+": "10001+"}
_COMPANY_SIZES = set(_PEOPLE_SIZES)
_POSTED = {"24h": "past_24h", "week": "past_week", "month": "past_month"}
_SORT = {"relevance": "relevance", "date": "date_posted"}
_COUNTRY_ALIASES = {"UK": "GB"}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower().lstrip("@")
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0].split("?")[0]


def _strings(value) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    return [str(x).strip() for x in items if str(x).strip()]


def _limit(capability: str, p: dict) -> int:
    try:
        return max(1, int(p.get("limit") or LIMITS[capability]))
    except (TypeError, ValueError):
        return LIMITS[capability]


def _cond(column: str, op: str, value) -> dict:
    return {"column": column, "type": op, "value": value}


def _any_of(conditions: list[dict]) -> dict | None:
    if not conditions:
        return None
    return conditions[0] if len(conditions) == 1 else {"op": "or", "conditions": conditions}


def _country_code(text: str) -> str:
    """A two-letter country code as written (US, GB, FR), else ""."""
    s = text.strip()
    if len(s) == 2 and s.isalpha() and s.isupper():
        return _COUNTRY_ALIASES.get(s, s)
    return ""


def _is_linkedin_page(value: str) -> bool:
    return "linkedin.com/" in value.lower()


def _people_filters(p: dict) -> dict:
    if p.get("cursor") is not None:
        raise err("provider_not_available", "cursor continues a lead-database search; dataforb2b pages by offset.")
    if _strings(p.get("person_ids")):
        raise err("provider_not_available", "person_ids come from another route's preview; dataforb2b cannot reveal them.")
    if _strings(p.get("seniority")):
        raise err("provider_not_available", "dataforb2b has no seniority filter; pass titles instead.")
    if _strings(p.get("company_domains")):
        raise err("provider_not_available", "dataforb2b people search has no employer domain filter; pass company names.")
    companies = _strings(p.get("companies"))
    if any(_is_linkedin_page(c) for c in companies):
        raise err("provider_not_available", "dataforb2b matches employers by name, not by LinkedIn page URL.")
    sizes = _strings(p.get("company_headcount"))
    if any(s not in _PEOPLE_SIZES for s in sizes):
        raise err("provider_not_available", "dataforb2b does not know one of these headcount ranges.")
    conditions = []
    titles = _any_of([_cond("current_title", "like", t) for t in _strings(p.get("titles"))])
    if titles:
        conditions.append(titles)
    places = []
    for loc in _strings(p.get("locations")):
        code = _country_code(loc)
        places.append(_cond("profile_country", "=", code) if code else _cond("profile_location", "like", loc))
    if _any_of(places):
        conditions.append(_any_of(places))
    if _strings(p.get("industries")):
        conditions.append(_cond("current_company_industry", "in", _strings(p.get("industries"))))
    if sizes:
        conditions.append(_cond("current_company_size", "in", sorted({_PEOPLE_SIZES[s] for s in sizes})))
    if companies:
        conditions.append(_cond("current_company", "in", companies))
    if str(p.get("query") or "").strip():
        conditions.append(_cond("keyword", "like", str(p["query"]).strip()))
    if not conditions:
        raise err("provider_not_available", "dataforb2b needs at least one filter: titles, companies, locations, industries, headcount or a query.")
    return {"op": "and", "conditions": conditions}


def _company_filters(p: dict) -> dict:
    sizes = _strings(p.get("headcount"))
    if any(s not in _COMPANY_SIZES for s in sizes):
        raise err("provider_not_available", "dataforb2b does not know one of these headcount ranges.")
    conditions = [_cond("keyword", "like", str(p["query"]).strip())]
    loc = str(p.get("location") or "").strip()
    if loc:
        code = _country_code(loc)
        if code:
            conditions.append(_cond("country_iso_code", "=", code))
        else:
            place = loc.split(",")[0].strip()
            conditions.append({"op": "or", "conditions": [_cond("city", "=", place), _cond("region", "=", place)]})
    if sizes:
        conditions.append(_cond("employee_count", "in", sizes))
    industries = [s.lower() for s in _strings(p.get("industries"))]
    if industries:
        conditions.append(_cond("industry", "in", industries))
    return {"op": "and", "conditions": conditions}


def _domain_filter(domain: str, verified: bool = False) -> dict:
    conditions = [_cond("domain", "=", _clean_domain(domain))]
    if verified:
        conditions.append(_cond("page_verified", "=", True))
    return {"op": "and", "conditions": conditions}


# A domain is not unique in the company index: subsidiaries and product pages
# reuse the parent's domain, and search rows are not ordered by size. Before a
# paid search, a free count decides which rows to read: all of them when there
# are few, else only the verified pages, else none (a free miss).
DOMAIN_MAX_ROWS = {"company.enrich": 1, "company.technologies": 1, "company.funding": 1, "contact.find": 5}
SHARED_DOMAIN = "several companies use this domain and none stands out as its main page"


def _profile_url(value: str) -> str:
    """A LinkedIn member profile URL from a URL or a bare public id; "" for anything else."""
    v = str(value or "").strip().lstrip("@")
    if not v:
        return ""
    low = v.lower()
    if "linkedin.com/in/" in low:
        return v if low.startswith("http") else f"https://{v.removeprefix('//')}"
    if "/" in v or "." in v or " " in v:
        return ""
    return f"https://www.linkedin.com/in/{v}"


def _post_platform(p: dict) -> str:
    """linkedin or x for a post URL, "" when the provider does not read it."""
    url = str(p.get("url") or "").lower()
    asked = str(p.get("platform") or "").lower()
    found = "x" if ("x.com/" in url or "twitter.com/" in url) else "linkedin" if "linkedin.com/" in url else ""
    if asked and asked != found:
        return ""
    return found


def _jobs_company(p: dict) -> str:
    c = str(p.get("company") or "").strip()
    if not c:
        return ""
    if _is_linkedin_page(c) or c.lower().startswith(("http://", "https://", "www.")) or ("." in c and " " not in c):
        return ""
    return c


def _body(capability: str, p: dict) -> dict:
    """The request body for single-call capabilities."""
    if capability == "people.search":
        return {"filters": _people_filters(p), "count": _limit(capability, p), "offset": 0}
    if capability == "company.search":
        return {"filters": _company_filters(p), "count": _limit(capability, p), "offset": 0}
    if capability in ("company.enrich", "company.technologies", "company.funding"):
        if capability == "company.enrich" and _is_linkedin_page(str(p.get("linkedin_url") or "")):
            return {"company_identifier": str(p["linkedin_url"]).strip()}
        return {"filters": _domain_filter(p["domain"]), "count": 1, "offset": 0}
    if capability == "person.enrich":
        if p.get("profile_url"):
            return {"profile_identifier": _profile_url(p["profile_url"]), "enrich_profile": True}
        return {"email": str(p["email"]).strip().lower()}
    if capability == "contact.phone":
        return {"profile_identifier": _profile_url(p["profile_url"]), "enrich_phone": True}
    if capability == "company.jobs":
        body: dict = {"platform": "linkedin", "count": _limit(capability, p), "offset": 0}
        if _jobs_company(p):
            body["company_name"] = _jobs_company(p)
        if str(p.get("query") or "").strip():
            body["keyword"] = str(p["query"]).strip()
        if str(p.get("location") or "").strip():
            body["location"] = str(p["location"]).strip()
        if p.get("posted_within"):
            body["date_posted"] = _POSTED[str(p["posted_within"]).lower()]
        return body
    if capability == "social.search":
        body = {"platform": "twitter" if str(p["platform"]).lower() == "x" else "linkedin",
                "keyword": str(p["query"]).strip(), "count": _limit(capability, p)}
        if p.get("sort"):
            body["sort_by"] = _SORT[str(p["sort"]).lower()]
        if p.get("posted_within"):
            body["date_posted"] = _POSTED[str(p["posted_within"]).lower()]
        return body
    if capability == "social.posts":
        return {"platform": "linkedin", "author_profile_url": _profile_url(p["handle"]), "count": _limit(capability, p)}
    if capability == "social.comments":
        return {"post_url": str(p["url"]).strip(), "include": ["comments"], "engagement_count": _limit(capability, p)}
    raise err("provider_not_available", f"dataforb2b does not serve {capability}.")


def _path(capability: str, p: dict) -> str:
    if capability == "company.enrich" and _is_linkedin_page(str(p.get("linkedin_url") or "")):
        return "/enrich/company"
    if capability == "person.enrich" and not p.get("profile_url"):
        return "/enrich/reverse-email"
    return ENDPOINTS[capability][0]


def _detail(body: dict) -> str:
    d = body.get("detail") if isinstance(body, dict) else None
    if isinstance(d, dict):
        d = d.get("error") or d.get("message") or str(d)
    elif isinstance(d, list):
        d = "; ".join(str(x.get("msg") if isinstance(x, dict) else x) for x in d[:3])
    return str(d or (body or {}).get("_miss") or (body or {}).get("message") or "")[:200]


def _results(body: dict) -> list[dict]:
    rows = body.get("results") if isinstance(body, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _records(body: dict) -> float:
    try:
        return float((body or {}).get("credits_used") or 0)
    except (TypeError, ValueError):
        return 0.0


def _current_role(profile: dict) -> dict:
    jobs = [e for e in profile.get("experience") or [] if isinstance(e, dict)]
    return next((e for e in jobs if e.get("is_current")), {})


def _company_of(role: dict) -> dict:
    return role.get("company") if isinstance(role.get("company"), dict) else {}


def _size_range(size: dict) -> str:
    low, high = size.get("range_min"), size.get("range_max")
    if low is None:
        return ""
    return f"{low}-{high}" if high is not None else f"{low}+"


def _place(hq) -> dict:
    hq = hq if isinstance(hq, dict) else {}
    return {"city": hq.get("city") or "", "state": hq.get("region") or "", "country": hq.get("country") or ""}


def _place_text(hq) -> str:
    loc = _place(hq)
    return ", ".join(x for x in (loc["city"], loc["state"], loc["country"]) if x)


def _domain_of(c: dict, asked: str = "") -> str:
    website = str((c.get("links") or {}).get("website") or "")
    if website:
        return company_domain(_clean_domain(website), website, c.get("name") or "")
    return asked


def _slug(url: str) -> str:
    u = str(url or "").rstrip("/")
    return u.rsplit("/", 1)[-1] if "/company/" in u else ""


def _iso(value) -> str:
    """Epoch seconds or milliseconds as ISO 8601 UTC; strings unchanged."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10_000_000_000 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _person_row(r: dict) -> dict:
    """Same keys as the other people.search routes. The provider gives no employer domain or email here."""
    role = _current_role(r)
    first, last = r.get("first_name") or "", r.get("last_name") or ""
    return {"name": " ".join(x for x in (first, last) if x), "first_name": first, "last_name": last,
            "headline": r.get("headline") or "", "location": r.get("location") or "",
            "current_title": role.get("title") or "", "current_company": _company_of(role).get("name") or "",
            "company_domain": "", "linkedin_url": str((r.get("links") or {}).get("linkedin") or "").rstrip("/"),
            "email": "", "email_status": "", "seniority": "",
            "country": r.get("country") or "", "id": r.get("id") or ""}


def _company_row(c: dict) -> dict:
    """Same keys as the other company.search routes."""
    links, size = c.get("links") or {}, c.get("size") or {}
    linkedin = str(links.get("linkedin") or "").rstrip("/")
    return {"name": c.get("name") or "", "domain": _domain_of(c), "website": links.get("website") or "",
            "linkedin_url": linkedin, "universal_name": _slug(linkedin), "tagline": c.get("tagline") or "",
            "description": str(c.get("description") or "")[:2000], "industry": c.get("industry") or "",
            "type": c.get("company_type") or "", "employee_range": _size_range(size),
            "employee_count": size.get("employees"), "founded": c.get("founded_year"),
            "followers": (c.get("metrics") or {}).get("followers"),
            "specialties": [str(x) for x in c.get("categories") or [] if x][:30],
            "location": _place_text(c.get("headquarters")), "phone": "", "id": c.get("id") or ""}


def _company(body: dict) -> dict:
    """The one company an enrich or a by-domain search answered with, {} when none."""
    c = body.get("company") if isinstance(body.get("company"), dict) else None
    if c is None:
        rows = _results(body)
        c = rows[0] if rows else {}
    return c


def _rounds(funding: dict) -> list[dict]:
    rows = []
    for r in funding.get("rounds") or []:
        if isinstance(r, dict):
            rows.append({"type": r.get("round") or "", "amount": r.get("amount_usd"),
                         "currency": "USD" if r.get("amount_usd") is not None else "",
                         "date": str(r.get("date") or "")[:10]})
    return sorted(rows, key=lambda x: x["date"], reverse=True)


def _names(value) -> list[str]:
    items = value if isinstance(value, list) else []
    return [str(x.get("name") if isinstance(x, dict) else x) for x in items
            if (x.get("name") if isinstance(x, dict) else x)]


def _profile(body: dict) -> dict:
    p = body.get("profile")
    return p if isinstance(p, dict) else {}


def _enriched_person(profile: dict) -> dict:
    """person.enrich output from the provider's profile object."""
    role = _current_role(profile)
    company = _company_of(role)
    first, last = profile.get("first_name") or "", profile.get("last_name") or ""
    full = " ".join(x for x in (first, last) if x)
    roles = []
    for e in profile.get("experience") or []:
        if not isinstance(e, dict):
            continue
        c = _company_of(e)
        roles.append({"title": e.get("title") or "", "company": c.get("name") or "",
                      "company_linkedin_url": c.get("url") or "", "company_id": c.get("id") or "",
                      "location": e.get("location") or "", "employment_type": e.get("employment_type") or "",
                      "start": e.get("start_date") or "", "end": e.get("end_date") or "",
                      "duration_months": e.get("duration_months"), "current": bool(e.get("is_current")),
                      "description": str(e.get("description") or "")[:1000]})
    education = []
    for e in profile.get("education") or []:
        if not isinstance(e, dict):
            continue
        school = e.get("school") if isinstance(e.get("school"), dict) else {}
        education.append({"school": school.get("name") or "", "school_linkedin_url": school.get("url") or "",
                          "degree": e.get("degree") or "", "field_of_study": e.get("field_of_study") or "",
                          "start": str(e.get("start_date") or ""), "end": str(e.get("end_date") or ""),
                          "description": str(e.get("description") or "")[:500]})
    certifications = [{"title": c.get("name") or "", "issuer": c.get("authority") or "",
                       "date": c.get("start_date") or "", "url": c.get("url") or ""}
                      for c in profile.get("certifications") or [] if isinstance(c, dict) and c.get("name")]
    return {
        "person": {"name": full, "full_name": full, "first_name": first, "last_name": last,
                   "headline": profile.get("headline") or "", "about": str(profile.get("summary") or "")[:2000],
                   "location": profile.get("location") or "", "country_code": profile.get("country") or "",
                   "industry": profile.get("industry") or "",
                   "linkedin_url": str((profile.get("links") or {}).get("linkedin") or "").rstrip("/"),
                   "photo_url": profile.get("profile_picture_url") or "",
                   "current_title": role.get("title") or "", "current_company": company.get("name") or "",
                   "last_updated": profile.get("last_updated") or "", "id": profile.get("id") or ""},
        "role_history": roles,
        "company": {"name": company.get("name") or "", "linkedin_url": company.get("url") or "",
                    "id": company.get("id") or "", "industry": company.get("industry") or "",
                    "size": company.get("size") or ""},
        "education": education,
        "skills": [str(s) for s in profile.get("skills") or [] if s],
        "languages": [{"name": x.get("name") or "", "proficiency": x.get("proficiency") or ""}
                      for x in profile.get("languages") or [] if isinstance(x, dict) and x.get("name")],
        "certifications": certifications,
    }


def _post_row(r: dict) -> dict:
    """Same keys as the other social.posts and social.search routes."""
    row = {"id": str(r.get("post_id") or ""), "url": r.get("url") or "", "text": str(r.get("text") or "")[:2000],
           "created_at": _iso(r.get("created_at")), "author": r.get("author_name") or "",
           "author_handle": r.get("author_handle") or "",
           "engagement": {"likes": r.get("like_count"), "replies": r.get("comment_count"),
                          "reposts": r.get("repost_count"), "views": r.get("view_count")},
           "is_repost": bool(r.get("is_repost"))}
    if r.get("author_profile_url"):
        row["author_url"] = r["author_profile_url"]
    if r.get("author_bio"):
        row["author_headline"] = str(r["author_bio"])[:300]
    if str(r.get("author_profile_picture") or "").startswith("https://"):
        row["author_avatar_url"] = r["author_profile_picture"]
    return row


def _posts(capability: str, body: dict) -> list[dict]:
    rows = _results(body)
    if capability == "social.posts":
        rows = [r for r in rows if not r.get("is_repost")]
    return rows


def _comments(body: dict) -> list[dict]:
    post = (_results(body) or [{}])[0]
    return [c for c in post.get("comments") or [] if isinstance(c, dict)]


def _comment_row(c: dict) -> dict:
    author = c.get("author") if isinstance(c.get("author"), dict) else {}
    row = {"text": str(c.get("text") or "")[:2000], "author": author.get("name") or "",
           "created_at": _iso(c.get("created_at"))}
    if author.get("profile_url"):
        row["author_url"] = author["profile_url"]
    if author.get("headline"):
        row["author_headline"] = str(author["headline"])[:300]
    return row


def _job_row(j: dict) -> dict:
    """Same keys as the other company.jobs routes."""
    return {"title": j.get("title") or "", "company": j.get("company_name") or "",
            "company_url": j.get("company_url") or "", "company_domain": j.get("company_domain") or "",
            "location": j.get("location") or "", "posted_at": j.get("posted_at") or j.get("date_posted") or "",
            "url": j.get("job_url") or "", "employment_type": j.get("employment_type") or "",
            "experience_level": j.get("seniority_level") or "", "remote": j.get("is_remote"),
            "salary": j.get("salary") or "", "status": j.get("status") or "",
            "description": str(j.get("description") or "")[:1500]}


def _rows(capability: str, body: dict) -> list[dict]:
    if capability == "social.comments":
        return _comments(body)
    if capability in ("social.search", "social.posts"):
        return _posts(capability, body)
    return _results(body)


class DataForB2BAdapter:
    provider_slug = "dataforb2b"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"dataforb2b does not serve {capability}.")
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        p = payload
        if capability in SEARCHES and _limit(capability, p) > MAX_ROWS[capability]:
            raise err("provider_not_available", f"dataforb2b returns up to {MAX_ROWS[capability]} rows a call.")
        if capability in PLATFORMS and capability != "social.comments" \
                and str(p.get("platform") or "").lower() not in PLATFORMS[capability]:
            raise err("provider_not_available", f"dataforb2b serves {capability} on {', '.join(PLATFORMS[capability])} only.")
        if capability == "person.enrich":
            if not p.get("profile_url") and not p.get("email"):
                raise err("provider_not_available", "dataforb2b enriches a person from a LinkedIn profile_url or a work email.")
            if p.get("profile_url") and not _profile_url(p["profile_url"]):
                raise err("provider_not_available", "dataforb2b takes a LinkedIn member profile URL.")
            if not p.get("profile_url") and "@" not in str(p["email"]):
                raise err("invalid_request", "email must contain an @.")
        if capability == "contact.phone" and not _profile_url(p.get("profile_url") or ""):
            raise err("provider_not_available", "dataforb2b finds a phone from a LinkedIn profile_url.")
        if capability == "contact.find" and "." not in _clean_domain(p["company_domain"]):
            raise err("provider_not_available", "dataforb2b needs the company's domain, e.g. acme.com.")
        if capability == "company.jobs":
            if p.get("domain") and not p.get("company"):
                raise err("provider_not_available", "dataforb2b searches a company's jobs by its name, not by its domain.")
            if p.get("company") and not _jobs_company(p):
                raise err("provider_not_available", "dataforb2b searches a company's jobs by its name, not by a domain or page URL.")
            if not p.get("company") and not str(p.get("query") or "").strip():
                raise err("provider_not_available", "dataforb2b needs a company name or a query.")
            if p.get("posted_within") and str(p["posted_within"]).lower() not in _POSTED:
                raise err("provider_not_available", "dataforb2b filters postings from the last 24h, week or month.")
        if capability == "social.search":
            if p.get("posted_within") and str(p["posted_within"]).lower() not in _POSTED:
                raise err("provider_not_available", "dataforb2b filters posts from the last 24h, week or month.")
            if p.get("sort") and str(p["sort"]).lower() not in _SORT:
                raise err("provider_not_available", "dataforb2b sorts posts by relevance or date.")
        if capability == "social.posts" and not _profile_url(p["handle"]):
            raise err("provider_not_available", "dataforb2b reads the posts of a LinkedIn member profile, not a company page.")
        if capability == "social.comments" and not _post_platform(p):
            raise err("provider_not_available", "dataforb2b reads comments on LinkedIn and X posts.")
        if capability != "contact.find":
            _body(capability, p)
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING[capability]
        if capability in SEARCHES:
            return Quote(price_micro=pricing["base"] + pricing["per_result"] * min(_limit(capability, payload), MAX_ROWS[capability]))
        return Quote(price_micro=pricing["base"])

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """List price of the rows that came back, when they are fewer than asked."""
        if capability not in SEARCHES:
            return None
        return PRICING[capability]["base"] + PRICING[capability]["per_result"] * len(_rows(capability, response.payload))

    def _post(self, path: str, body: dict, timeout: float) -> tuple[int, dict]:
        r = httpx.post(f"{API_BASE}{path}", json=body, timeout=timeout,
                       headers={"api_key": get_settings().dataforb2b_api_key, "Content-Type": "application/json"})
        return r.status_code, parse_json(r)

    def _count_companies(self, filters: dict) -> tuple[int, int]:
        code, body = self._post("/search/count", {"category": "companies", "filters": filters}, TIMEOUT_S)
        return code, int(body.get("total_results") or 0) if code == 200 else 0

    def _domain_rows(self, domain: str, max_rows: int) -> tuple[int, dict | None, str]:
        """(status, filter, miss reason): the company filter to search for a domain, or None for a free miss."""
        code, total = self._count_companies(_domain_filter(domain))
        if code != 200:
            return code, None, ""
        if total == 0:
            return 200, None, "no company uses this domain"
        if total == 1:
            return 200, _domain_filter(domain), ""
        code, verified = self._count_companies(_domain_filter(domain, verified=True))
        if code != 200:
            return code, None, ""
        if 1 <= verified <= max_rows:
            return 200, _domain_filter(domain, verified=True), ""
        if total <= max_rows:
            return 200, _domain_filter(domain), ""
        return 200, None, SHARED_DOMAIN

    def _find(self, payload: dict) -> tuple[int, dict]:
        """contact.find in three calls. Each answer carries the records spent so far in credits_used."""
        domain = _clean_domain(payload["company_domain"])
        code, filters, why = self._domain_rows(domain, DOMAIN_MAX_ROWS["contact.find"])
        if code != 200:
            return code, {"error": "dataforb2b count failed"}
        if filters is None:
            return 200, {"_miss": why, "credits_used": 0.0}
        code, companies = self._post("/search/companies", {"filters": filters, "count": DOMAIN_MAX_ROWS["contact.find"],
                                                           "offset": 0}, TIMEOUT_S)
        spent = _records(companies) if code == 200 else 0.0
        if code != 200:
            return code, companies
        ids = [c["id"] for c in _results(companies) if c.get("id")]
        if not ids:
            return 200, {"_miss": "no company uses this domain", "credits_used": spent}
        who = {"op": "and", "conditions": [_cond("first_name", "=", str(payload["first_name"]).strip()),
                                           _cond("last_name", "=", str(payload["last_name"]).strip()),
                                           _cond("current_company_id", "in", ids)]}
        code, people = self._post("/search/people", {"filters": who, "count": 1, "offset": 0}, TIMEOUT_S)
        if code != 200:
            return code, {**people, "credits_used": spent}
        spent += _records(people)
        rows = _results(people)
        if not rows:
            return 200, {"_miss": "no person with this name works at this company", "credits_used": spent}
        if int(people.get("total") or 0) > 1:
            return 200, {"_miss": "several people with this name work at this company", "credits_used": spent}
        code, found = self._post("/enrich/profile", {"profile_identifier": rows[0]["id"], "enrich_work_email": True,
                                                     "company_domain": domain}, CONTACT_TIMEOUT_S)
        spent += _records(found) if code == 200 else 0.0
        return code, {**found, "credits_used": spent, "_person": rows[0], "_domain": domain}

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        took = lambda: int((time.monotonic() - started) * 1000)
        try:
            if capability == "contact.find":
                code, body = self._find(payload)
            elif capability in DOMAIN_MAX_ROWS and _path(capability, payload) == "/search/companies":
                code, filters, why = self._domain_rows(payload["domain"], DOMAIN_MAX_ROWS[capability])
                if code == 200 and filters is None:
                    body = {"results": [], "_miss": why, "credits_used": 0.0}
                elif code == 200:
                    code, body = self._post("/search/companies", {"filters": filters, "count": 1, "offset": 0}, TIMEOUT_S)
                else:
                    body = {"error": "dataforb2b count failed"}
            else:
                timeout = CONTACT_TIMEOUT_S if capability == "contact.phone" else TIMEOUT_S
                code, body = self._post(_path(capability, payload), _body(capability, payload), timeout)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "dataforb2b timed out"}, took())
        if capability in ("company.enrich", "company.technologies", "company.funding"):
            body = {**body, "_domain": _clean_domain(payload["domain"])}
        return RawProviderResponse(code, body, took())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload if isinstance(response.payload, dict) else {}, response.status_code
        detail = _detail(body)
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no result")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="dataforb2b timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="dataforb2b rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="dataforb2b rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False,
                           detail=f"dataforb2b platform account cannot pay for this call: {detail}".rstrip(": "))
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"dataforb2b HTTP {code}: {detail}".rstrip(": "))
        if capability in SEARCHES:
            return Outcome("succeeded", billable=True) if _rows(capability, body) else no_match
        if capability == "company.enrich":
            return Outcome("succeeded", billable=True) if _company(body).get("name") else no_match
        if capability == "company.technologies":
            return Outcome("succeeded", billable=True) if _company(body).get("technologies") else no_match
        if capability == "company.funding":
            funding = _company(body).get("funding") if isinstance(_company(body).get("funding"), dict) else {}
            return Outcome("succeeded", billable=True) if funding.get("stage") or funding.get("rounds") else no_match
        if capability == "person.enrich":
            p = _profile(body)
            return Outcome("succeeded", billable=True) if p.get("first_name") or p.get("experience") else no_match
        if capability == "contact.find":
            return Outcome("succeeded", billable=True) if body.get("work_email") else no_match
        if capability == "contact.phone":
            return Outcome("succeeded", billable=True) if body.get("phone") else no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        """credits_used counts records; a phone is paid in contact credits it leaves out."""
        body = response.payload if isinstance(response.payload, dict) else {}
        micro = round(_records(body) * RECORD_USD * 1_000_000)
        if capability == "contact.phone" and response.status_code == 200 and body.get("phone"):
            micro += round(PHONE_USD * 1_000_000)
        return micro, "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload if isinstance(response.payload, dict) else {}
        if capability == "people.search":
            people = [_person_row(r) for r in _results(b)]
            return {"people": people, "provider_items": len(people), "total": b.get("total"),
                    "next_cursor": None, "has_more": bool(b.get("has_next_page"))}
        if capability == "company.search":
            rows = [_company_row(r) for r in _results(b)]
            return {"companies": rows, "provider_items": len(rows), "total": b.get("total")}
        if capability == "company.jobs":
            jobs = [_job_row(j) for j in _results(b)]
            return {"jobs": jobs, "total": b.get("total"), "provider_items": len(jobs)}
        if capability in ("social.search", "social.posts"):
            posts = [_post_row(r) for r in _posts(capability, b)]
            return {"posts": posts, "provider_items": len(posts)}
        if capability == "social.comments":
            rows = [_comment_row(c) for c in _comments(b)]
            return {"comments": rows, "provider_items": len(rows)}
        if capability in ("company.enrich", "company.technologies", "company.funding"):
            c = _company(b)
            links, size = c.get("links") or {}, c.get("size") or {}
            head = {"name": c.get("name") or "", "domain": _domain_of(c, b.get("_domain") or ""),
                    "profile_url": str(links.get("linkedin") or "").rstrip("/"), "id": c.get("id") or ""}
            funding = c.get("funding") if isinstance(c.get("funding"), dict) else {}
            if capability == "company.technologies":
                techs = [{"name": t.get("name") or "", "category": t.get("category") or "",
                          "confidence": t.get("confidence") or "", "sources": t.get("sources") or []}
                         for t in c.get("technologies") or [] if isinstance(t, dict) and t.get("name")]
                return {"company": head, "technologies": techs, "provider_items": len(techs)}
            if capability == "company.funding":
                return {"company": head, "total_funding": None,
                        "latest_round": {"type": funding.get("stage") or "", "amount": funding.get("last_round_amount"),
                                         "currency": funding.get("last_round_currency") or "",
                                         "date": str(funding.get("last_round_date") or "")[:10]},
                        "funding_rounds": _rounds(funding), "rounds_count": funding.get("total_rounds"),
                        "investors": _names(funding.get("investors"))}
            growth = c.get("growth") if isinstance(c.get("growth"), dict) else {}
            return {
                "company": {**head, "description": c.get("description") or "", "tagline": c.get("tagline") or "",
                            "logo_url": c.get("logo_url") or "", "website": links.get("website") or "",
                            "type": c.get("company_type") or ""},
                "industry": c.get("industry") or "",
                "employee_range": _size_range(size), "employee_count": size.get("employees"),
                "founded": c.get("founded_year"), "location": _place(c.get("headquarters")),
                "followers": (c.get("metrics") or {}).get("followers"),
                "funding": funding.get("stage") or "", "funding_rounds": _rounds(funding)[:10],
                "specialties": [str(x) for x in c.get("categories") or [] if x][:30],
                "technologies": [t.get("name") for t in c.get("technologies") or [] if isinstance(t, dict) and t.get("name")][:50],
                "headcount_growth": {"1m": growth.get("percent_1m"), "6m": growth.get("percent_6m"),
                                     "12m": growth.get("percent_12m")},
            }
        if capability == "person.enrich":
            out = _enriched_person(_profile(b))
            if b.get("match_method"):
                out["match_method"] = b["match_method"]
            return out
        if capability == "contact.find":
            person = b.get("_person") if isinstance(b.get("_person"), dict) else {}
            role = _current_role(person)
            owner = b.get("work_email_company") if isinstance(b.get("work_email_company"), dict) else {}
            return {
                "email": str(b.get("work_email") or "").lower(),
                "status": "unknown" if b.get("work_email") else "",
                "employment_verified": None,
                "mx_provider": b.get("work_email_provider") or "",
                "person": {"first_name": person.get("first_name") or "", "last_name": person.get("last_name") or "",
                           "position": role.get("title") or "", "headline": person.get("headline") or "",
                           "linkedin_url": str((person.get("links") or {}).get("linkedin") or "").rstrip("/")},
                "company": {"name": owner.get("name") or _company_of(role).get("name") or "",
                            "domain": b.get("_domain") or ""},
            }
        if capability == "contact.phone":
            return {"phone": b.get("phone") or "", "type": ""}
        return {"raw": b}
