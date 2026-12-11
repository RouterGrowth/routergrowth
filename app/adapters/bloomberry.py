"""Bloomberry adapter (2026-10-30): which B2B software a company starts and stops using.

  company.technologies → GET /enrichments/tech.json  a domain's stack, with start dates
  technology.changes   → GET /signals/tech.json      who started or stopped a vendor or category, newest first
  technology.customers → GET /accounts/tech.json     who uses a vendor or category now
  technology.products  → GET /vendors/all_vendors.json  is a product tracked: its exact name, category and reach. Free"""

import difflib
import time
from datetime import date, datetime, timezone

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.revealera.com"
TIMEOUT = httpx.Timeout(30, connect=4)
CONNECT_TRIES = 3
LIST_TTL_S = 86_400
LIST_RETRY_S = 30
CREDIT_USD = 0.0
PAGE_MAX = 20

ENDPOINTS: dict[str, list[str]] = {
    "company.technologies": ["/enrichments/tech.json"],
    "technology.changes": ["/signals/tech.json"],
    "technology.customers": ["/accounts/tech.json"],
    "technology.products": ["/vendors/all_vendors.json"],
}
CREDITS = {"company.technologies": 1, "technology.changes": 10, "technology.customers": 2, "technology.products": 0}
ROWS = {"company.technologies": "vendors", "technology.changes": "signals", "technology.customers": "users",
        "technology.products": "products"}
PER_ROW = {"technology.changes", "technology.customers"}
VERIFIED: set[str] = {"company.technologies", "technology.changes", "technology.customers", "technology.products"}
LIMITS = {"technology.changes": 5, "technology.customers": 20, "technology.products": 20}
PRICING: dict[str, dict[str, int]] = {
    "company.technologies": {"base": price(CREDITS["company.technologies"] * CREDIT_USD), "per_result": 0},
    "technology.changes": {"base": price(0.0), "per_result": per_result(CREDITS["technology.changes"] * CREDIT_USD)},
    "technology.customers": {"base": price(0.0), "per_result": per_result(CREDITS["technology.customers"] * CREDIT_USD)},
    "technology.products": {"base": 0, "per_result": 0},
}

CHANGE_FILTERS = {"started": "new_only", "stopped": "churn_only"}
CHANGES = {"subscribed": "started", "usage": "started", "unsubscribed": "stopped", "stop_usage": "stopped",
           "upgrade": "upgraded", "downgrade": "downgraded"}
SIZES = ("1 employee", "2-10", "11-50", "51-200", "201-500", "501-1,000", "1,001-5,000", "5,001-10,000", "10,001+")

_lists: dict[str, tuple[float, dict[str, str]]] = {}
_products: dict[str, tuple[float, list[dict]]] = {}
NO_STOPS = "Bloomberry does not track stops for {vendor}: an empty answer does not mean nobody left"


def _get(url: str, **kw) -> httpx.Response:
    """GET, trying again when the connection itself failed: nothing was sent, so nothing was charged."""
    for attempt in range(CONNECT_TRIES):
        try:
            return httpx.get(url, timeout=TIMEOUT, **kw)
        except (httpx.ConnectTimeout, httpx.ConnectError):
            if attempt == CONNECT_TRIES - 1:
                raise
    raise AssertionError("unreachable")


def _names(kind: str) -> dict[str, str]:
    """One of Bloomberry's public value lists, lowercase name -> exact name.
    Empty only when it has never been readable."""
    cached = _lists.get(kind)
    now = time.monotonic()
    if cached and now < cached[0]:
        return cached[1]
    try:
        r = _get(f"{API_BASE}/{kind}.txt")
        fresh = {ln.strip().lower(): ln.strip() for ln in r.text.splitlines() if ln.strip()} if r.status_code == 200 else {}
    except httpx.HTTPError:
        fresh = {}
    names = fresh or (cached[1] if cached else {})
    _lists[kind] = (now + (LIST_TTL_S if fresh else LIST_RETRY_S), names)
    return names


def _resolve(kind: str, field: str, value) -> str:
    """The exact spelling Bloomberry filters on, or a refusal naming the closest ones."""
    v = str(value).strip()
    names = _names(kind)
    if not names:
        raise err("provider_not_available", f"Bloomberry's {field} list could not be read, so '{v}' could not be checked. "
                                             "Nothing was charged; try again shortly.")
    low = v.lower()
    if low in names:
        return names[low]
    containing = sorted((key for key in names if low in key), key=lambda key: (not key.startswith(low), len(key)))
    close = difflib.get_close_matches(low, names, n=5, cutoff=0.6)
    suggestions = [names[key] for key in dict.fromkeys(containing + close)][:8]
    raise err("invalid_request",
              f"{field} '{v}' is not on Bloomberry's list{', which names each product' if kind == 'vendors' else ''}. "
              + (f"Closest: {', '.join(suggestions)}." if suggestions else f"The full list: {API_BASE}/{kind}.txt"),
              {"field": field, "suggestions": suggestions, "list": f"{API_BASE}/{kind}.txt"})


def _json_list(r) -> list:
    """A list answer's items: parse_json hands a non-dict body back under "raw"."""
    body = parse_json(r).get("raw") if r.status_code == 200 else None
    return body if isinstance(body, list) else []


def _vendors() -> list[dict]:
    """Bloomberry's product list, one dict a product: the exact name its filters take, what people
    call it, category, market, how it is detected, since when, whether stops are tracked and how
    many companies are on it. Read with two free calls and kept a day. When the endpoint cannot be
    read the public name list stands in, names only; empty only when neither was ever readable."""
    cached = _products.get("rows")
    now = time.monotonic()
    if cached and now < cached[0]:
        return cached[1]
    key = get_settings().bloomberry_api_key
    rows: list[dict] = []
    full = False
    try:
        r = _get(f"{API_BASE}/vendors/all_vendors.json", params={"api_key": key}, headers={"Accept": "application/json"})
        raw = [v for v in _json_list(r) if isinstance(v, dict) and v.get("name")]
        counts: dict[str, int] = {}
        if raw:
            full = True
            try:
                c = _get(f"{API_BASE}/vendors/all_vendors.json", params={"api_key": key, "show_counts": "true"},
                         headers={"Accept": "application/json"})
                counts = {str(v.get("name")): v.get("num_companies") for v in _json_list(c)
                          if isinstance(v, dict) and isinstance(v.get("num_companies"), int)}
            except httpx.HTTPError:
                counts = {}
        for v in raw:
            if v.get("keep_private"):
                continue
            churn = v.get("track_churn")
            rows.append({"name": str(v["name"]).strip(), "display_name": str(v.get("display_name") or v["name"]).strip(),
                         "category": v.get("category") or "", "group": v.get("upper_level_category") or "",
                         "market": v.get("market") or "", "website": _clean_domain(v.get("url") or ""),
                         "detected_from": str(v.get("source") or "").replace("javsacript", "javascript"),
                         "stops_tracked": churn if isinstance(churn, bool) else None,
                         "data_since": _day(v.get("trend_begin_date")), "companies": counts.get(str(v["name"])),
                         "domains": sorted({_clean_domain(d) for d in str(v.get("associated_domains") or "").split(",") if d.strip()})})
    except httpx.HTTPError:
        rows = []
    if not rows and not full:
        rows = [{"name": n, "display_name": n, "category": "", "group": "", "market": "", "website": "", "detected_from": "",
                 "stops_tracked": None, "data_since": "", "companies": None, "domains": []} for n in _names("vendors").values()]
    rows = rows or (cached[1] if cached else [])
    _products["rows"] = (now + (LIST_TTL_S if full else LIST_RETRY_S), rows)
    return rows


def _tracks_stops(vendor: str) -> bool | None:
    """Whether Bloomberry tracks stops for this exact product name; None when the list does not say."""
    for v in _vendors():
        if v["name"] == vendor:
            return v["stops_tracked"]
    return None


def _find_products(query: str, category: str, limit: int) -> dict:
    """The products matching a name, a website or a category, the ones on the most companies first."""
    rows = _vendors()
    if not rows:
        raise err("provider_not_available", "Bloomberry's product list could not be read. Nothing was charged; try again shortly.")
    if category:
        rows = [v for v in rows if v["category"].lower() == category.lower()]
    q = query.strip().lower()
    site = _clean_domain(q) if "." in q and " " not in q else ""

    def rank(v: dict) -> int | None:
        name, shown = v["name"].lower(), v["display_name"].lower()
        if q in (name, shown):
            return 0
        if site and (site == v["website"] or site in v["domains"]):
            return 1
        if name.startswith(q) or shown.startswith(q):
            return 2
        return 3 if q in name or q in shown else None

    ranked = [(0 if not q else rank(v), v) for v in rows]
    found = sorted(((r, v) for r, v in ranked if r is not None), key=lambda x: (x[0], -(x[1]["companies"] or 0), x[1]["name"]))
    closest: list[str] = []
    if q and not found:
        names = {v["name"].lower(): v["name"] for v in rows} | {v["display_name"].lower(): v["name"] for v in rows}
        closest = list(dict.fromkeys(names[k] for k in difflib.get_close_matches(q, names, n=5, cutoff=0.6)))
    products = [{k: val for k, val in v.items() if k != "domains"} for _, v in found[:limit]]
    return {"tracked": bool(found), "products": products, "total": len(found), "closest": closest}


def _clean_domain(domain) -> str:
    d = str(domain or "").strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _values(p: dict, field: str) -> list[str]:
    """An array field, or one string with ';' between values (never ',': sizes and industries contain commas)."""
    v = p.get(field)
    if v in (None, "", []):
        return []
    items = v.split(";") if isinstance(v, str) else v if isinstance(v, list) else None
    if items is None:
        raise err("invalid_request", f"{field} must be an array of strings.")
    return [str(i).strip() for i in items if str(i).strip()]


def _limit(capability: str, p: dict) -> int:
    try:
        return max(1, min(int(p.get("limit") or LIMITS[capability]), PAGE_MAX))
    except (TypeError, ValueError):
        return LIMITS[capability]


def _iso_date(p: dict, field: str) -> None:
    if p.get(field):
        try:
            date.fromisoformat(str(p[field]))
        except ValueError:
            raise err("invalid_request", f"{field} must be a date as YYYY-MM-DD; got {str(p[field])[:40]!r}.") from None


def _params(capability: str, p: dict) -> dict:
    """The request for this input, every filter already validated and resolved."""
    if capability == "company.technologies":
        return {"domain": _clean_domain(p["domain"])}
    params: dict = {"limit": _limit(capability, p)}
    if p.get("domain"):
        params["domain"] = _clean_domain(p["domain"])
    if p.get("vendor"):
        params["vendor_name"] = _resolve("vendors", "vendor", p["vendor"])
    if p.get("category"):
        params["category"] = _resolve("categories", "category", p["category"])
    if _values(p, "company_sizes"):
        params["company_employee_size_range"] = ";".join(_values(p, "company_sizes"))
    if _values(p, "industries"):
        params["company_industry"] = ";".join(_resolve("linkedin_industries", "industries", i) for i in _values(p, "industries"))
    if _values(p, "countries"):
        params["company_country"] = ";".join(c.upper() for c in _values(p, "countries"))
    if _values(p, "exclude_domains"):
        params["exclude_domains"] = ";".join(_clean_domain(d) for d in _values(p, "exclude_domains"))
    if p.get("cursor"):
        params["next_token"] = str(p["cursor"])
    if capability == "technology.changes":
        if p.get("change") in CHANGE_FILTERS:
            params[CHANGE_FILTERS[p["change"]]] = "true"
        if p.get("since"):
            params["begin_date"] = str(p["since"])
        if p.get("until"):
            params["end_date"] = str(p["until"])
        if p.get("exclude_churned"):
            params["omit_churned"] = "true"
        if p.get("exclude_current_customers"):
            params["omit_current_customers"] = "true"
    return params


def _rows(capability: str, response: RawProviderResponse) -> list[dict]:
    rows = response.payload.get(ROWS[capability]) if isinstance(response.payload, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _day(value) -> str:
    """A start date as YYYY-MM-DD: an epoch on enrichment, already a date on customers."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).date().isoformat()
    return str(value)[:10]


def _company(r: dict) -> dict:
    handle = r.get("linkedin_username")
    return {"name": r.get("company_name") or "", "domain": r.get("domain") or "",
            "linkedin_url": f"https://www.linkedin.com/company/{handle}" if handle else "",
            "industry": r.get("industry") or "", "size": str(r.get("company_size_range") or "").replace("\u2013", "-"),
            "country": r.get("country") or "", "description": r.get("company_description") or ""}


def _vendor(r: dict) -> dict:
    return {"name": r.get("vendor_name") or "", "url": r.get("vendor_url") or "", "category": r.get("vendor_category") or ""}


def _change(r: dict) -> dict:
    kind = r.get("change_type") or ""
    source = str(r.get("vendor_source") or "").replace("javsacript", "javascript")
    return {"id": str(r.get("id") or ""), "change": CHANGES.get(kind, kind), "change_type": kind,
            "detected_at": r.get("change_date") or "", "detected_from": source,
            "description": r.get("change_description") or "", "company": _company(r), "vendor": _vendor(r),
            "plan": r.get("plan_name") or "", "source_url": r.get("context_url") or ""}


def _customer(r: dict) -> dict:
    return {"id": str(r.get("id") or ""), "first_seen": _day(r.get("usage_started_at")), "company": _company(r),
            "vendor": _vendor(r), "plan": r.get("plan_name") or "", "source_url": r.get("context_url") or ""}


def _technology(r: dict) -> dict:
    return {"name": r.get("vendor_name") or "", "category": r.get("vendor_category") or "",
            "group": r.get("vendor_upper_level_category") or "", "url": r.get("vendor_url") or "",
            "first_seen": _day(r.get("usage_started_at")), "plan": r.get("plan_names") or ""}


class BloomberryAdapter:
    provider_slug = "bloomberry"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro
        self.credits_remaining: str | None = None
        self.no_stops = ""

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"bloomberry does not serve {capability}.")
        unknown = [k for k in payload if k not in CAPABILITIES[capability]["input_schema"]["properties"]]
        if unknown:
            raise err("invalid_request", f"Unknown input field(s): {', '.join(unknown)}.")
        if capability == "company.technologies":
            if not _clean_domain(payload.get("domain")):
                raise err("invalid_request", "domain is required.")
            return payload
        if capability == "technology.products":
            if not str(payload.get("query") or "").strip() and not payload.get("category"):
                raise err("invalid_request", "Pass query (a product name, part of one, or the vendor's website), category, or both.",
                          {"required_one_of": ["query", "category"]})
            if payload.get("category"):
                _resolve("categories", "category", payload["category"])
            return payload
        allowed = ("vendor", "category", "domain") if capability == "technology.changes" else ("vendor", "category")
        given = [f for f in allowed if payload.get(f)]
        if len(given) != 1:
            raise err("invalid_request", f"Pass exactly one of {', '.join(allowed)}"
                                         + (f"; got {', '.join(given)}." if given else "."), {"required_one_of": list(allowed)})
        if capability == "technology.changes":
            if payload.get("change") not in (None, "", "all", *CHANGE_FILTERS):
                raise err("invalid_request", "change must be all, started or stopped.")
            _iso_date(payload, "since")
            _iso_date(payload, "until")
        bad = [s for s in _values(payload, "company_sizes") if s not in SIZES]
        if bad:
            raise err("invalid_request", f"company_sizes takes {', '.join(SIZES)}; got {', '.join(bad)}.")
        _params(capability, payload)
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING[capability]
        rows = _limit(capability, payload) if capability in PER_ROW else 0
        return Quote(price_micro=pricing["base"] + pricing["per_result"] * rows)

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        if capability not in PER_ROW:
            return None
        return PRICING[capability]["base"] + PRICING[capability]["per_result"] * len(_rows(capability, response))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        took = lambda: int((time.monotonic() - started) * 1000)
        if capability == "technology.products":
            category = _resolve("categories", "category", payload["category"]) if payload.get("category") else ""
            return RawProviderResponse(200, _find_products(str(payload.get("query") or ""), category, _limit(capability, payload)), took())
        params = _params(capability, payload)
        self.no_stops = ""
        if capability == "technology.changes" and params.get("churn_only") and params.get("vendor_name"):
            try:
                if _tracks_stops(params["vendor_name"]) is False:
                    self.no_stops = NO_STOPS.format(vendor=params["vendor_name"])
            except httpx.HTTPError:
                pass
        try:
            r = _get(f"{API_BASE}{ENDPOINTS[capability][0]}", params={**params, "api_key": get_settings().bloomberry_api_key},
                     headers={"Accept": "application/json"})
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "bloomberry timed out"}, took())
        self.credits_remaining = r.headers.get("X-Credits-Month-Remaining")
        body = parse_json(r)
        if capability == "company.technologies":
            body["domain"] = params["domain"]
        return RawProviderResponse(r.status_code, body, took())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        code = response.status_code
        body = response.payload if isinstance(response.payload, dict) else {}
        detail = str(body.get("error") or body.get("message") or "")[:300]
        if capability == "technology.products" and code == 200:
            return Outcome("succeeded", billable=False, detail="" if body.get("products") else "not on Bloomberry's product list")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="bloomberry timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="bloomberry rate limit")
        if code == 401:
            return Outcome("provider_error", billable=False, detail="bloomberry rejected the platform credentials")
        if code == 402 or (code >= 400 and "credit" in detail.lower()):
            return Outcome("provider_error", billable=False, detail="bloomberry account is out of credits")
        if code == 404:
            return Outcome("no_match", billable=False, detail="bloomberry has no record for this input")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"bloomberry HTTP {code}: {detail}" if detail else f"bloomberry HTTP {code}")
        if not isinstance(body.get(ROWS[capability]), list):
            return Outcome("provider_error", billable=False, detail=f"bloomberry answered without {ROWS[capability]}")
        if _rows(capability, response):
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=False, detail=self.no_stops or "bloomberry has no rows for this input")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        rows = len(_rows(capability, response))
        billed = rows if capability in PER_ROW else min(rows, 1)
        return round(billed * CREDITS[capability] * CREDIT_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        rows = _rows(capability, response)
        if capability == "technology.products":
            return {**response.payload, "provider_items": len(rows)}
        if capability == "company.technologies":
            return {"company": {"domain": response.payload.get("domain") or ""},
                    "technologies": [_technology(r) for r in rows], "provider_items": len(rows)}
        paging = response.payload.get("pagination") or {}
        token = paging.get("next_token") or ""
        key, row = ("changes", _change) if capability == "technology.changes" else ("customers", _customer)
        return {key: [row(r) for r in rows], "total": paging.get("total_items"), "next_cursor": token,
                "has_more": bool(token), "provider_items": len(rows)}
