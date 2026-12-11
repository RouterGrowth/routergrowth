"""Icypeas adapter (2026-10-09): the cheapest verified email finder we can
resell, the contact.find and contact.verify waterfall opener, and since
2026-10-10 the first route of people.search and company.search too.

  contact.find    → POST /api/email-search          firstname + lastname + domainOrCompany
  contact.verify  → POST /api/email-verification    email
  people.search   → POST /api/find-people           the lead database, by filters
  company.search  → POST /api/find-companies        the company database, by keyword and location"""

import difflib
import hashlib
import json
import re
import secrets
import threading
import time
import unicodedata
import uuid
from datetime import timedelta
from pathlib import Path

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json
from .links import company_domain

API_BASE = "https://app.icypeas.com/api"
READ_PATH = "/bulk-single-searchs/read"
HTTP_TIMEOUT_S = 15
DEADLINE_S = 45
FIRST_READ_S = 2.0
READ_GAP_S = 4.0
PAGE = 100
ROW_TTL_S = 120

CREDIT_USD = 0.0
VERIFY_CREDITS = 0.1
SEARCH_CREDITS = 0.02
SEARCH_MAX = 200

PATHS: dict[str, str] = {
    "contact.find": "/email-search",
    "contact.verify": "/email-verification",
    "people.search": "/find-people",
    "company.search": "/find-companies",
}
SEARCHES = {"people.search", "company.search"}
HELD: set[str] = set()
ENDPOINTS: dict[str, list[str]] = {cap: [path] for cap, path in PATHS.items() if cap not in HELD}
LIMITS = {"people.search": 25, "company.search": 10}
TASKS = {"contact.find": "email-search", "contact.verify": "email-verification"}
VERIFIED: set[str] = {"contact.find", "contact.verify", "people.search", "company.search"}
PRICING: dict[str, dict[str, int]] = {
    "contact.find": {"base": price(CREDIT_USD), "per_result": 0},
    "contact.verify": {"base": price(VERIFY_CREDITS * CREDIT_USD), "per_result": 0},
    "people.search": {"base": price(0.0), "per_result": per_result(SEARCH_CREDITS * CREDIT_USD)},
    "company.search": {"base": price(0.0), "per_result": per_result(SEARCH_CREDITS * CREDIT_USD)},
}

PENDING = {"NONE", "SCHEDULED", "IN_PROGRESS"}
FOUND = {"FOUND", "DEBITED"}
MISSED = {"NOT_FOUND", "DEBITED_NOT_FOUND"}
SURE = {"ultra_sure", "very_sure"}

_HEADCOUNT = {"1-10": (1, 10), "11-50": (11, 50), "51-200": (51, 200), "201-500": (201, 500),
              "501-1000": (501, 1000), "1001-5000": (1001, 5000), "5001-10000": (5001, 10000), "10001+": (10001, None)}
_SENIORITY_TITLES = {"cxo": ["Chief", "CEO", "CTO", "CFO", "COO", "CMO", "CRO"], "vp": ["VP", "Vice President"],
                     "director": ["Director"], "manager": ["Manager"], "partner": ["Partner"],
                     "owner": ["Owner", "Founder"], "senior": ["Senior"]}

_INDUSTRIES = {line.strip().lower(): line.strip()
               for line in (Path(__file__).with_name("icypeas_industries.txt")).read_text().splitlines() if line.strip()}

_LEGAL_FORMS = {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "company", "plc",
                "sa", "sas", "sasu", "sarl", "eurl", "gmbh", "ag", "kg", "bv", "nv", "srl", "spa", "pty", "pte",
                "oy", "ab", "as", "aps", "lp", "llp", "pc"}

_lock = threading.Lock()
_last_read = 0.0
_waiting: dict[str, int] = {}
_rows: dict[str, tuple[float, dict]] = {}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower().lstrip("@")
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _body(capability: str, p: dict, external_id: str) -> dict:
    custom = {"custom": {"externalId": external_id}}
    if capability == "contact.find":
        return {"firstname": str(p["first_name"]).strip(), "lastname": str(p["last_name"]).strip(),
                "domainOrCompany": _clean_domain(p["company_domain"]), **custom}
    return {"email": str(p["email"]).strip().lower(), **custom}


def _strings(value) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    return [str(x).strip() for x in items if str(x).strip()]


def _limit(capability: str, p: dict) -> int:
    try:
        return max(1, int(p.get("limit") or LIMITS[capability]))
    except (TypeError, ValueError):
        return LIMITS[capability]


def _headcount_range(buckets: list[str]) -> dict:
    """One range for the buckets asked. Buckets with a gap between them are not
    one range, and a range across the gap would return companies nobody asked for."""
    order = list(_HEADCOUNT)
    picked = sorted({order.index(b) for b in buckets if b in _HEADCOUNT})
    if not picked or picked != list(range(picked[0], picked[-1] + 1)):
        raise err("provider_not_available", "icypeas filters headcount as one range; these sizes are not adjacent.")
    low, high = _HEADCOUNT[order[picked[0]]][0], _HEADCOUNT[order[picked[-1]]][1]
    return {">=": low, **({"<=": high} if high else {})}


def _stem(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") else word


def _closest_industries(name: str, n: int = 3) -> list[str]:
    """LinkedIn industry names that share a word with name, shortest first; else near spellings."""
    words = {_stem(w) for w in re.findall(r"[a-z]+", name.lower()) if len(w) > 2}
    scored = sorted((-len(words & {_stem(w) for w in re.findall(r"[a-z]+", low)}), len(real), real)
                    for low, real in _INDUSTRIES.items())
    shared = [real for overlap, _, real in scored if overlap < 0][:n]
    compact = re.sub(r"[^a-z]", "", name.lower())
    joined = sorted((real for low, real in _INDUSTRIES.items() if len(compact) > 3 and compact in re.sub(r"[^a-z]", "", low)),
                    key=len)[:n]
    return shared or joined or [_INDUSTRIES[m] for m in difflib.get_close_matches(name.lower(), list(_INDUSTRIES), n=n, cutoff=0.6)]


def _industry_names(industries: list[str]) -> list[str]:
    """LinkedIn's spelling of each industry asked, or provider_not_available
    naming the closest ones. A keyword off the list used to go to the lead
    database as currentCompany.keyword, a free-text match on company text:
    "skilled trades" returned staffing franchises that place tradespeople
    (Backloop report, 2026-11-09). Such a keyword now goes to a route that
    takes keywords, and the detail tells the agent the exact names."""
    off_list = [i for i in industries if i.lower() not in _INDUSTRIES]
    if off_list:
        near = _closest_industries(off_list[0])
        raise err("provider_not_available", f"icypeas filters industry by LinkedIn's industry names; "
                                            f"{', '.join(off_list[:3])} is not one"
                                            + (f" (closest: {', '.join(near)})" if near else "") + ".")
    return list(dict.fromkeys(_INDUSTRIES[i.lower()] for i in industries))[:200]


def _company_key(name) -> str:
    """A company name as compared: accents, case, punctuation, a leading "the"
    and trailing legal forms dropped ("Google LLC" == "google")."""
    raw = str(name or "").strip()
    words = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode().lower())
    if words[:1] == ["the"] and len(words) > 1:
        words = words[1:]
    while len(words) > 1 and words[-1] in _LEGAL_FORMS:
        words.pop()
    return " ".join(words) or raw.casefold()


def _company_page(url) -> str:
    m = re.search(r"linkedin\.com/company/([^/?#]+)", str(url or "").lower())
    return m.group(1) if m else ""


def _same_site(site: str, asked: str) -> bool:
    return bool(site) and (site == asked or site.endswith("." + asked) or asked.endswith("." + site))


def _employer_screen(p: dict):
    """The test a returned row must pass when the search names its employers,
    None when it names none. The lead database matches currentCompanyName and
    currentCompanyWebsite word by word: "Medium" also returned Medium Clinic
    and PT Tekgar Graha Medium, "medium.com" a CTO at Tarmac.IO (Backloop
    report, 2026-11-09). A row stays when its current company has one of the
    names asked, sits on one of the domains asked, or is one of the LinkedIn
    pages asked; the rest are dropped, unbilled."""
    companies = _strings(p.get("companies"))
    names = {_company_key(c) for c in companies if "linkedin.com/" not in c.lower()}
    domains = {_clean_domain(d) for d in _strings(p.get("company_domains"))}
    if not names and not domains:
        return None
    pages = {_company_page(c) for c in companies if "linkedin.com/" in c.lower()} - {""}

    def keep(lead: dict) -> bool:
        site = _first(lead, "lastCompanyWebsite")
        return (_company_key(_first(lead, "lastCompanyName")) in names
                or (bool(site) and any(_same_site(_clean_domain(site), d) for d in domains))
                or (bool(pages) and _company_page(_first(lead, "lastCompanyUrl")) in pages))
    return keep


def _people_query(p: dict) -> dict:
    if _strings(p.get("person_ids")):
        raise err("provider_not_available", "person_ids come from another route's preview; icypeas cannot reveal them.")
    titles, seniority = _strings(p.get("titles")), [s.lower() for s in _strings(p.get("seniority"))]
    if seniority and titles:
        raise err("provider_not_available", "icypeas has no seniority filter to combine with titles.")
    if seniority:
        if any(s not in _SENIORITY_TITLES for s in seniority):
            raise err("provider_not_available", "icypeas has no title that stands for this seniority.")
        titles = [t for s in seniority for t in _SENIORITY_TITLES[s]]
    names = [c for c in _strings(p.get("companies")) if "linkedin.com/" not in c.lower()]
    pages = [c for c in _strings(p.get("companies")) if "linkedin.com/" in c.lower()]
    industries = _strings(p.get("industries"))
    include = {
        "currentJobTitle": titles,
        "location": _strings(p.get("locations")),
        "currentCompany.industry": _industry_names(industries) if industries else [],
        "currentCompanyName": names,
        "currentCompanyId": pages,
        "currentCompanyWebsite": [_clean_domain(d) for d in _strings(p.get("company_domains"))],
        "keyword": _strings(p.get("query")),
    }
    query: dict = {k: {"include": v[:200]} for k, v in include.items() if v}
    if _strings(p.get("company_headcount")):
        query["currentCompany.headcount"] = _headcount_range(_strings(p.get("company_headcount")))
    if not query:
        raise err("invalid_request", "people.search needs at least one filter: titles, companies, locations or a query.")
    return query


def _query_key(query: dict) -> str:
    return hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()[:16]


CURSOR_KIND = "search_cursor"
CURSOR_DAYS = 7


def _bad_cursor():
    return err("invalid_cursor", "cursor is not a next_cursor from a people.search with these same filters. "
                                 "Pass next_cursor unchanged with the filters of the search that returned it, "
                                 "or drop cursor to start from the first page.")


def _resolve_cursor(resources, cursor, query: dict) -> dict:
    """{"t": Icypeas's next-page token, "n": rows already delivered}, or invalid_cursor.
    Icypeas's token runs to ~18 KB, too heavy to send through an agent's context
    on every page, so it stays here, filed under a short cursor that belongs to
    the workspace and to the filters it was read with. Without a registry (a
    quote or a check outside a run) only the cursor's shape is checked."""
    text = str(cursor or "").strip()
    if not text.startswith("cur_") or len(text) > 64:
        raise _bad_cursor()
    if resources is None:
        return {}
    row = resources.get(CURSOR_KIND, text)
    if row is None or row["external_id"] != _query_key(query) or not row["meta"].get("t"):
        raise _bad_cursor()
    return row["meta"]


def _save_cursor(resources, query: dict, token: str, delivered: int) -> str:
    cursor = "cur_" + secrets.token_urlsafe(12)
    resources.prune(CURSOR_KIND, timedelta(days=CURSOR_DAYS))
    resources.put(CURSOR_KIND, cursor, _query_key(query), {"t": token, "n": delivered})
    return cursor


def continue_search(payload: dict, routing_opts: dict, resources) -> dict:
    """Routing for a people.search that carries a cursor: only the lead database
    can read its next page, so the run is pinned there and never falls back to a
    route that would sell the first page again. Refused before routing, unbilled."""
    _resolve_cursor(resources, payload["cursor"], _people_query(payload))
    if routing_opts.get("provider", "auto") not in ("auto", "icypeas"):
        raise err("invalid_request", "cursor continues a lead-database search: set routing.provider to auto or icypeas.")
    return {**routing_opts, "provider": "icypeas"}


def _search_body(capability: str, p: dict, resources=None) -> dict:
    size = {"pagination": {"size": min(_limit(capability, p), SEARCH_MAX)}}
    if capability == "people.search":
        query = _people_query(p)
        if p.get("cursor") is not None:
            token = _resolve_cursor(resources, p["cursor"], query).get("t")
            if token:
                size["pagination"]["token"] = token
        return {"query": query, **size}
    query: dict = {"keyword": {"include": [str(p["query"]).strip()]}}
    if str(p.get("location") or "").strip():
        query["location"] = {"include": [str(p["location"]).strip()]}
    if _strings(p.get("headcount")):
        query["headcount"] = _headcount_range(_strings(p.get("headcount")))
    industries = _strings(p.get("industries"))
    if industries:
        query["industry"] = {"include": _industry_names(industries)}
    return {"query": query, **size}


def _leads(body: dict) -> list[dict]:
    return [r for r in body.get("leads") or [] if isinstance(r, dict)]


def _first(row: dict, *keys: str) -> str:
    for k in keys:
        if row.get(k):
            return str(row[k]).strip()
    return ""


def _employee_range(count) -> str:
    try:
        n = int(count)
    except (TypeError, ValueError):
        return ""
    return next((label for label, (_, high) in _HEADCOUNT.items() if high is None or n <= high), "")


def _person_row(r: dict) -> dict:
    """Same keys as the other people routes. The row is not in Icypeas's docs;
    these are the fields a live search returned (2026-10-09). "last" is the
    current job."""
    first, last, website = _first(r, "firstname"), _first(r, "lastname"), _first(r, "lastCompanyWebsite")
    return {"name": " ".join(x for x in (first, last) if x), "first_name": first, "last_name": last,
            "headline": _first(r, "headline"), "location": _first(r, "address"),
            "current_title": _first(r, "lastJobTitle"), "current_company": _first(r, "lastCompanyName"),
            "company_domain": company_domain(_clean_domain(website), website, _first(r, "lastCompanyName")) if website else "",
            "linkedin_url": _first(r, "profileUrl").rstrip("/"),
            "email": "", "email_status": "", "seniority": ""}


def _specialties(value) -> list[str]:
    """The company database sends [{"value": "fintech"}, ...] (2026-11-06); plain strings are kept too."""
    items = value if isinstance(value, list) else []
    return _strings([x.get("value") or "" if isinstance(x, dict) else x for x in items])


def _company_row(r: dict) -> dict:
    """Same keys as the other company search routes, from what the company database carries."""
    website = _first(r, "website")
    domain = company_domain(_clean_domain(website), website, _first(r, "name")) if website else ""
    return {"name": _first(r, "name"), "domain": domain, "website": website,
            "linkedin_url": _first(r, "url").rstrip("/"), "universal_name": _first(r, "lid"), "tagline": "",
            "description": _first(r, "description")[:2000], "industry": _first(r, "industry"), "type": "",
            "employee_range": _employee_range(r.get("numberOfEmployees")), "employee_count": r.get("numberOfEmployees"),
            "founded": None, "followers": None, "specialties": _specialties(r.get("specialties"))[:30],
            "location": _first(r, "address"), "phone": "", "id": _first(r, "_id")}


def _item(body: dict) -> dict:
    item = body.get("item")
    return item if isinstance(item, dict) else {}


def _email(item: dict) -> dict:
    """The first email of a finished row, {} when there is none."""
    emails = (item.get("results") or {}).get("emails") or []
    first = emails[0] if emails and isinstance(emails[0], dict) else {}
    return first if "@" in str(first.get("email") or "") else {}


def _error_detail(body: dict) -> str:
    errors = body.get("validationErrors")
    if isinstance(errors, list) and errors:
        return ", ".join(str(e.get("message") or e.get("type") or "") for e in errors if isinstance(e, dict))[:200]
    return str(body.get("message") or body.get("error") or "")[:200]


def _claim_read() -> bool:
    """True when this thread may spend one of the process's rationed reads now."""
    global _last_read
    now = time.monotonic()
    with _lock:
        if now - _last_read < READ_GAP_S:
            return False
        _last_read = now
        return True


def _take(keys: tuple[str, str]) -> dict | None:
    with _lock:
        for k in keys:
            hit = _rows.pop(k, None)
            if hit:
                return hit[1]
    return None


def _read(task: str, keys: tuple[str, str], headers: dict, direct: bool) -> tuple[int, dict, bool]:
    """One read of the results route: this lookup alone (direct), or the latest
    page of single searches when others wait too. Finished rows go to the shared
    table. Returns (HTTP status, body, whether this lookup was on the page)."""
    body = {"id": keys[0]} if direct else {"mode": "single", "type": task, "limit": PAGE}
    try:
        r = httpx.post(f"{API_BASE}{READ_PATH}", json=body, headers=headers, timeout=HTTP_TIMEOUT_S)
    except httpx.HTTPError:
        return 0, {}, True
    payload = parse_json(r)
    if r.status_code != 200 or payload.get("success") is False:
        return r.status_code, payload, True
    seen, now = False, time.monotonic()
    with _lock:
        for k in [k for k, (at, _) in _rows.items() if now - at > ROW_TTL_S]:
            del _rows[k]
        for row in payload.get("items") or []:
            if not isinstance(row, dict):
                continue
            ids = {str(row.get("_id") or ""), str((row.get("userData") or {}).get("externalId") or "")} - {""}
            if direct and not ids:
                ids = {keys[0]}
            mine = bool(ids & set(keys))
            seen = seen or mine
            if str(row.get("status") or "") in PENDING:
                continue
            for k in (set(keys) if mine else ids):
                _rows[k] = (now, row)
    return 200, payload, seen


def _await(task: str, keys: tuple[str, str], headers: dict, deadline: float) -> tuple[int, dict]:
    """Wait for a queued lookup's finished row. (200, row) or (error status, body)."""
    with _lock:
        _waiting[task] = _waiting.get(task, 0) + 1
    try:
        direct = False
        time.sleep(FIRST_READ_S)
        while True:
            row = _take(keys)
            if row:
                return 200, row
            if time.monotonic() >= deadline:
                return 408, {"error": "icypeas did not finish in time"}
            if _claim_read():
                with _lock:
                    alone = _waiting.get(task, 0) <= 1
                code, body, seen = _read(task, keys, headers, direct or alone)
                if code in (401, 402, 403):
                    return code, body
                direct = direct or not seen
                continue
            time.sleep(0.25)
    finally:
        with _lock:
            _waiting[task] -= 1


class IcypeasAdapter:
    provider_slug = "icypeas"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in PATHS:
            raise err("provider_not_available", f"icypeas does not serve {capability}.")
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability == "contact.verify" and "@" not in str(payload["email"]):
            raise err("invalid_request", "email must contain an @.")
        if capability in SEARCHES:
            if _limit(capability, payload) > SEARCH_MAX:
                raise err("provider_not_available", f"icypeas returns up to {SEARCH_MAX} rows a call.")
            _search_body(capability, payload)
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING.get(capability)
        if capability in SEARCHES:
            return Quote(price_micro=pricing["base"] + pricing["per_result"] * min(_limit(capability, payload), SEARCH_MAX))
        return Quote(price_micro=pricing["base"] if pricing else self.price_micro)

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """List price of the rows that came back, when they are fewer than asked."""
        if capability not in SEARCHES:
            return None
        return PRICING[capability]["base"] + PRICING[capability]["per_result"] * len(_leads(response.payload))

    def _search(self, capability: str, payload: dict, headers: dict, started: float) -> RawProviderResponse:
        took = lambda: int((time.monotonic() - started) * 1000)
        resources = (getattr(self, "context", None) or {}).get("resources")
        if capability == "people.search" and payload.get("cursor") is not None and resources is None:
            raise _bad_cursor()
        sent = _search_body(capability, payload, resources)
        try:
            r = httpx.post(f"{API_BASE}{PATHS[capability]}", json=sent, headers=headers, timeout=HTTP_TIMEOUT_S * 2)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "icypeas timed out"}, took())
        body = parse_json(r)
        if r.status_code == 200 and body.get("success") is False:
            return RawProviderResponse(502, body, took())
        if r.status_code == 200 and capability == "people.search":
            pagination = body.get("pagination") if isinstance(body.get("pagination"), dict) else {}
            token, total = pagination.get("token"), body.get("total")
            seen = int(_resolve_cursor(resources, payload["cursor"], sent["query"]).get("n") or 0) \
                if payload.get("cursor") is not None else 0
            fetched = _leads(body)
            delivered = seen + len(fetched)
            more = bool(token) and bool(fetched) and (not isinstance(total, int) or delivered < total)
            cursor = _save_cursor(resources, sent["query"], str(token), delivered) if more and resources is not None else None
            keep = _employer_screen(payload)
            kept = [r for r in fetched if keep(r)] if keep else fetched
            body = {**body, "leads": kept, "fetched": len(fetched), "screened_out": len(fetched) - len(kept),
                    "pagination": {k: v for k, v in pagination.items() if k != "token"},
                    "page": {"next_cursor": cursor, "has_more": cursor is not None}}
        return RawProviderResponse(r.status_code, body, took())

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        took = lambda: int((time.monotonic() - started) * 1000)
        headers = {"Authorization": get_settings().icypeas_api_key, "Content-Type": "application/json"}
        if capability in SEARCHES:
            return self._search(capability, payload, headers, started)
        external_id = uuid.uuid4().hex
        sent = _body(capability, payload, external_id)
        query = {k: v for k, v in sent.items() if k != "custom"}
        try:
            r = httpx.post(f"{API_BASE}{PATHS[capability]}", json=sent, headers=headers, timeout=HTTP_TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "icypeas timed out"}, took())
        body = parse_json(r)
        if r.status_code != 200:
            return RawProviderResponse(r.status_code, body, took())
        if body.get("success") is False:
            return RawProviderResponse(422 if body.get("validationErrors") else 502, body, took())
        item = _item(body)
        search_id = str(item.get("_id") or "")
        if str(item.get("status") or "") in PENDING and search_id:
            code, found = _await(TASKS[capability], (search_id, external_id), headers, started + DEADLINE_S)
            if code != 200:
                return RawProviderResponse(code, {**found, "search_id": search_id, "query": query}, took())
            item = found
        return RawProviderResponse(200, {"success": True, "item": item, "search_id": search_id, "query": query}, took())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = _error_detail(body)
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no result")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="icypeas timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="icypeas rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="icypeas rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="icypeas platform account is out of credits")
        if code == 422:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"icypeas HTTP {code}: {detail}")
        if capability in SEARCHES:
            if _leads(body):
                return Outcome("succeeded", billable=True)
            if body.get("screened_out"):
                return Outcome("no_match", billable=False,
                               detail=f"icypeas returned {body['screened_out']} people, none at the requested company")
            return no_match
        item = _item(body)
        status = str(item.get("status") or "")
        if status == "INSUFFICIENT_FUNDS":
            return Outcome("provider_error", billable=False, detail="icypeas platform account is out of credits")
        if status == "ABORTED" or status in PENDING:
            return Outcome("provider_error", billable=False, detail=f"icypeas left the search {status or 'without a status'}")
        certainty = str(_email(item).get("certainty") or "")
        if capability == "contact.find":
            return Outcome("succeeded", billable=True) if status in FOUND and _email(item) else no_match
        if capability == "contact.verify":
            if certainty in SURE or certainty == "undeliverable":
                return Outcome("succeeded", billable=True)
            if certainty == "probable":
                return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                               detail="icypeas read the address as probable (risky), not a valid or invalid verdict")
            return no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code == 408 and response.payload.get("search_id"):
            return None, None
        if response.status_code >= 400:
            return 0, "estimated"
        if capability in SEARCHES:
            rows = response.payload.get("fetched", len(_leads(response.payload)))
            return round(rows * SEARCH_CREDITS * CREDIT_USD * 1_000_000), "estimated"
        status = str(_item(response.payload).get("status") or "")
        if capability == "contact.find":
            return (round(CREDIT_USD * 1_000_000) if status in FOUND else 0), "estimated"
        tested = status in FOUND or status in MISSED
        return (round(VERIFY_CREDITS * CREDIT_USD * 1_000_000) if tested else 0), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        if capability == "people.search":
            body = response.payload
            people, page = [_person_row(r) for r in _leads(body)], body.get("page") or {}
            out = {"people": people, "provider_items": len(people), "total": body.get("total"),
                   "next_cursor": page.get("next_cursor"), "has_more": bool(page.get("has_more"))}
            if body.get("screened_out"):
                out["removed_other_employer"] = body["screened_out"]
            return out
        if capability == "company.search":
            rows = [_company_row(r) for r in _leads(response.payload)]
            return {"companies": rows, "provider_items": len(rows), "total": response.payload.get("total")}
        item, query = _item(response.payload), response.payload.get("query") or {}
        results, e = item.get("results") or {}, _email(item)
        certainty = str(e.get("certainty") or "")
        mx = {"mx_provider": e.get("mxProvider") or "", "mx_records": e.get("mxRecords") or []}
        if capability == "contact.find":
            return {
                "email": str(e.get("email") or "").lower(),
                "status": "valid" if certainty in SURE else "risky",
                "certainty": certainty,
                **mx,
                "person": {"first_name": results.get("firstname") or "", "last_name": results.get("lastname") or ""},
                "company": {"name": "", "domain": query.get("domainOrCompany") or ""},
            }
        status = "valid" if certainty in SURE else {"probable": "risky", "undeliverable": "invalid"}.get(certainty, "unknown")
        return {"email": str(e.get("email") or query.get("email") or "").lower(), "status": status,
                "certainty": certainty, "catch_all": None, **mx}
