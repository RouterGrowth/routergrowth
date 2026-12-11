"""Fundable adapter (2026-10-30): who raised, who invested, and the people behind both.

  funding.companies       → POST /companies             companies by their latest round, or by who backed them
  funding.people          → POST /people (company mode) founders and executives of those companies
  funding.round_investors → GET  /deals/{id}/investors  one round's firms, leads, partners and angels
  investor.search         → POST /investors             firms by where they sit and what they backed
  investor.profile        → GET  /investor              one firm's stats and contact details
  investor.people         → POST /people (investor mode) angels and lead partners by what they backed
  company.funding         → POST /companies by domain     one company's total raised and latest round, an offer
                            behind Apollo: an empty list spends no credit, so a company Fundable
                            does not hold is a free miss for the platform as well as the caller"""

import re
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json, path_id

API_BASE = "https://www.tryfundable.ai/api/v1"
TIMEOUT = httpx.Timeout(45, connect=5)
LOOKUP_TTL_S = 86_400
LOOKUP_GUESSES = 4
CREDIT_USD = 0.0
DEFAULT_LIMIT, MAX_LIMIT = 10, 200

ENDPOINTS: dict[str, list[str]] = {
    "funding.companies": ["/companies"],
    "funding.people": ["/people"],
    "funding.round_investors": ["/deals/{id}/investors"],
    "investor.search": ["/investors"],
    "investor.profile": ["/investor"],
    "investor.people": ["/people"],
    "company.funding": ["/companies"],
}
ROWS = {"funding.companies": "companies", "funding.people": "people", "investor.search": "investors", "investor.people": "people",
        "company.funding": "companies"}
PER_ROW = set(ROWS) - {"company.funding"}
VERIFIED: set[str] = set(ENDPOINTS) - {"funding.round_investors"}
PRICING: dict[str, dict[str, int]] = {
    **{cap: {"base": price(0.0), "per_result": per_result(CREDIT_USD)} for cap in PER_ROW},
    "funding.round_investors": {"base": price(CREDIT_USD), "per_result": 0},
    "investor.profile": {"base": price(CREDIT_USD), "per_result": 0},
    "company.funding": {"base": price(CREDIT_USD), "per_result": 0},
}

SIZES = ("1-10", "11-50", "51-100", "101-250", "251-500", "501-1000", "1001-5000", "5001-10000", "10001+")
IPO_STATUSES = ("public", "private")
ROLES = ("founder", "ceo", "key_person")
INVESTMENT_TYPES = ("all", "angel", "institutional")
_LATER_SERIES = "DEFGHIJKLM"
STAGES: dict[str, list[dict]] = {
    "pre_seed": [{"type": "SEED", "pre": True}],
    "seed": [{"type": "SEED"}],
    "pre_a": [{"type": "SERIES_A", "pre": True}],
    "series_a": [{"type": "SERIES_A"}],
    "series_b": [{"type": "SERIES_B"}],
    "series_c": [{"type": "SERIES_C"}],
    "series_d_plus": [{"type": f"SERIES_{letter}"} for letter in _LATER_SERIES],
    "safe": [{"type": "SAFE"}],
    "convertible": [{"type": "CONVERTIBLE_NOTE"}],
    "equity": [{"type": "EQUITY"}],
    "debt": [{"type": "DEBT_FINANCING"}],
    "grant": [{"type": "GRANT"}],
    "crowdfunding": [{"type": "CROWDFUNDING"}],
    "secondary": [{"type": "SECONDARY_MARKET"}],
    "unspecified": [{"type": "FUNDING_ROUND"}],
}
STAGE_OF_TYPE = {items[0]["type"]: stage for stage, items in STAGES.items() if len(items) == 1}
SORTS = {
    "funding.companies": ("most_recent_raise", "oldest_raise", "most_recent_founded", "oldest_founded", "largest_valuation",
                          "smallest_valuation", "largest_total_raise", "smallest_total_raise", "most_funding_rounds", "most_investors"),
    "funding.people": ("most_recent_deal_date", "total_raised", "latest_deal_size", "name"),
    "investor.search": ("most_recent_deal", "recent_deals", "deals_led_ltm", "total_deals", "matching_deals"),
    "investor.people": ("most_recent_deal_date", "total_deal_count", "deal_count_last_12_months", "lead_deal_count",
                        "lead_deal_count_last_12_months", "filtered_deal_count", "name"),
}
LOOKUP_ROWS = {"location": "locations", "industry": "industries"}

_lookups: dict[tuple[str, str], tuple[float, list[dict]]] = {}


def _headers() -> dict:
    return {"Authorization": f"Bearer {get_settings().fundable_api_key}", "Accept": "application/json"}


def _lookup(kind: str, name: str) -> list[dict]:
    """Rows from a free search endpoint, cached a day. A failed read is never cached."""
    key = (kind, name.lower())
    cached = _lookups.get(key)
    now = time.monotonic()
    if cached and now < cached[0]:
        return cached[1]
    try:
        r = httpx.get(f"{API_BASE}/{kind}/search", params={"name": name}, headers=_headers(), timeout=TIMEOUT)
        data = parse_json(r).get("data") if r.status_code == 200 else None
    except httpx.HTTPError:
        data = None
    rows = data.get(LOOKUP_ROWS[kind]) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise err("provider_not_available", f"Fundable's {kind} search could not be read, so '{name}' could not be checked. "
                                             "Nothing was charged; try again shortly.")
    rows = [row for row in rows if isinstance(row, dict) and row.get("permalink")]
    _lookups[key] = (now + LOOKUP_TTL_S, rows)
    return rows


def _name_guesses(permalink: str) -> list[str]:
    """What to search for a permalink, since search reads names: san-francisco-california -> san francisco california,
    san francisco, san. A suffix like the e067 in fintech-e067 is no part of the name."""
    words = re.sub(r"-[0-9a-f]{4}$", "", permalink).split("-")
    return [" ".join(words[:n]) for n in range(len(words), 0, -1)][:LOOKUP_GUESSES]


def _by_permalink(rows: list[dict], permalink: str) -> dict | None:
    return next((row for row in rows if str(row["permalink"]).lower() == permalink), None)


def _resolve(kind: str, field: str, value) -> dict:
    """The row a name stands for: an exact permalink, else an exact name. Refused with the closest otherwise,
    because Fundable silently drops a filter it does not recognize."""
    v = str(value).strip()
    low = v.lower()
    rows = _lookup(kind, v)
    exact = _by_permalink(rows, low)
    if not exact and " " not in low and "-" in low:
        for guess in _name_guesses(low):
            exact = _by_permalink(_lookup(kind, guess), low)
            if exact:
                break
    if exact:
        return exact
    named = [row for row in rows if str(row.get("name") or "").lower() == low]
    named.sort(key=lambda row: (row.get("industry_type") != "SUPER_CATEGORY", len(str(row["permalink"]))))
    if named:
        return named[0]
    suggestions = [f"{row.get('name')} ({row['permalink']})" for row in rows[:8]]
    raise err("invalid_request", f"{field} '{v}' is not a Fundable {kind}. "
              + (f"Closest: {', '.join(suggestions)}." if suggestions else "Try a broader name."),
              {"field": field, "suggestions": [row["permalink"] for row in rows[:8]]})


def _values(p: dict, field: str) -> list[str]:
    v = p.get(field)
    if v in (None, "", []):
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        raise err("invalid_request", f"{field} must be an array of strings.")
    return [str(i).strip() for i in v if str(i).strip()]


def _enum(p: dict, field: str, allowed) -> list[str]:
    values = _values(p, field)
    bad = [v for v in values if v not in allowed]
    if bad:
        raise err("invalid_request", f"{field} takes {', '.join(allowed)}; got {', '.join(bad)}.")
    return values


def _prune(block: dict) -> dict:
    """Fundable refuses empty arrays and unknown fields: send only what is set. False and 0 stay."""
    return {k: v for k, v in block.items() if v not in (None, "", [], {})}


def _stages(p: dict) -> list[dict]:
    return [item for stage in _enum(p, "stages", STAGES) for item in STAGES[stage]]


def _amount(p: dict, field: str):
    v = p.get(field)
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
        raise err("invalid_request", f"{field} must be a number of US dollars, 0 or more.")
    return v


def _day(p: dict, field: str) -> str | None:
    if not p.get(field):
        return None
    try:
        return date.fromisoformat(str(p[field])).isoformat()
    except ValueError:
        raise err("invalid_request", f"{field} must be a date as YYYY-MM-DD; got {str(p[field])[:40]!r}.") from None


def _window(p: dict) -> tuple[str | None, str | None]:
    """(first day, last day). since wins over days, as on funding.rounds; days counts today."""
    start, end = _day(p, "since"), _day(p, "until")
    if not start and p.get("days") not in (None, ""):
        try:
            days = int(p["days"])
        except (TypeError, ValueError):
            raise err("invalid_request", "days must be a whole number.") from None
        if days < 1:
            raise err("invalid_request", "days must be 1 or more.")
        start = (datetime.now(timezone.utc).date() - timedelta(days=days - 1)).isoformat()
    return start, end


def _limit(p: dict) -> int:
    try:
        return max(1, min(int(p.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def _page(p: dict) -> int:
    cursor = str(p.get("cursor") or "0")
    if not cursor.isdigit():
        raise err("invalid_request", "cursor must be the next_cursor of the previous page.")
    return int(cursor)


def _names(kind: str, field: str, p: dict, seen: list[dict]) -> list[dict]:
    rows = [(v, _resolve(kind, field, v)) for v in _values(p, field)]
    seen.extend({"field": field, "input": v, "permalink": row["permalink"], "name": row.get("name") or "",
                 "type": row.get("location_type") or row.get("industry_type") or ""} for v, row in rows)
    return [row for _, row in rows]


def _industries(p: dict, seen: list[dict], field: str = "industries") -> dict:
    rows = _names("industry", field, p, seen)
    return {"industries": [r["permalink"] for r in rows if r.get("industry_type") != "SUPER_CATEGORY"],
            "super_categories": [r["permalink"] for r in rows if r.get("industry_type") == "SUPER_CATEGORY"]}


def _locations(p: dict, seen: list[dict], field: str = "locations") -> list[str]:
    return [r["permalink"] for r in _names("location", field, p, seen)]


def _semantic(p: dict) -> dict:
    if p.get("min_relevance") not in (None, "") and not p.get("query"):
        raise err("invalid_request", "min_relevance only applies with query.")
    return {"search_query": p.get("query"), "min_relevance": p.get("min_relevance")} if p.get("query") else {}


def _company_filters(p: dict, seen: list[dict]) -> dict:
    return {**_industries(p, seen), "locations": _locations(p, seen), "employee_count": _enum(p, "company_sizes", SIZES),
            "ipo_status": _enum(p, "ipo_status", IPO_STATUSES), "total_raised_min": _amount(p, "min_total_raised_usd"),
            "total_raised_max": _amount(p, "max_total_raised_usd"), **_semantic(p)}


def _latest_round(p: dict) -> dict:
    start, end = _window(p)
    return {"financing_types": _stages(p), "size_min": _amount(p, "min_amount_usd"), "size_max": _amount(p, "max_amount_usd"),
            "date_start": start, "date_end": end}


def _paging(capability: str, p: dict) -> dict:
    sort = p.get("sort")
    if sort not in (None, "", *SORTS[capability]):
        raise err("invalid_request", f"sort takes {', '.join(SORTS[capability])}; got {sort}.")
    return _prune({"page": _page(p), "page_size": _limit(p), "sort_by": sort})


def _matching(p: dict) -> dict:
    if p.get("min_matching_deals") in (None, ""):
        return {}
    if isinstance(p["min_matching_deals"], bool) or not isinstance(p["min_matching_deals"], int) or p["min_matching_deals"] < 1:
        raise err("invalid_request", "min_matching_deals must be a whole number, 1 or more.")
    return {"min_matching_deals": p["min_matching_deals"]}


def _investor_id(p: dict) -> dict:
    """The one identifier /investor takes."""
    given = {api: p[field] for field, api in (("id", "id"), ("domain", "domain"), ("linkedin_url", "linkedin"), ("crunchbase_url", "crunchbase"))
             if p.get(field)}
    if len(given) != 1:
        raise err("invalid_request", "Pass exactly one of id, domain, linkedin_url or crunchbase_url.",
                  {"required_one_of": ["id", "domain", "linkedin_url", "crunchbase_url"]})
    return {k: str(v).strip() for k, v in given.items()}


def _clean_domain(value) -> str:
    d = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0].split("?")[0]


def _request(capability: str, p: dict) -> tuple[str, str, dict, list[dict]]:
    """(method, path, body or query, how names resolved) for this input, every filter validated and resolved."""
    seen: list[dict] = []
    if capability == "company.funding":
        domain = _clean_domain(p.get("domain"))
        if "." not in domain:
            raise err("invalid_request", "domain must be a company website, e.g. stripe.com.")
        return "POST", "/companies", {"identifiers": {"domains": [domain]}, "page": 0, "page_size": 1}, seen
    if capability == "funding.round_investors":
        return "GET", f"/deals/{path_id(p.get('round_id'), 'round_id')}/investors", {}, seen
    if capability == "investor.profile":
        return "GET", "/investor", _investor_id(p), seen
    if capability == "funding.companies":
        body = {"company": _prune(_company_filters(p, seen)),
                "latest_deal": _prune({**_latest_round(p), "created_start": _day(p, "added_since")}),
                "investors": _prune({"investor_ids": _values(p, "investor_ids")})}
    elif capability == "funding.people":
        body = {"person_type": "company",
                "person": _prune({"roles": _enum(p, "roles", ROLES), "job_titles": _values(p, "job_titles")}),
                "company": _prune({**_company_filters(p, seen), "ids": _values(p, "company_ids"), "latest_deal": _prune(_latest_round(p))})}
    elif capability == "investor.search":
        start, end = _window(p)
        body = {"investor": _prune({"locations": _locations(p, seen, "firm_locations"), "employee_count": _enum(p, "firm_sizes", SIZES)}),
                "company_investments": _prune({
                    **_industries(p, seen), "locations": _locations(p, seen, "portfolio_locations"),
                    "employee_count": _enum(p, "portfolio_sizes", SIZES), "financing_types": _stages(p),
                    "deal_size_min": _amount(p, "min_amount_usd"), "deal_size_max": _amount(p, "max_amount_usd"),
                    "deal_start_date": start, "deal_end_date": end, "only_lead_deals": True if p.get("only_lead_deals") else None,
                    **_matching(p), **_semantic(p)})}
    else:
        kind = p.get("investment_type")
        if kind not in (None, "", *INVESTMENT_TYPES):
            raise err("invalid_request", f"investment_type takes {', '.join(INVESTMENT_TYPES)}; got {kind}.")
        start, end = _window(p)
        body = {"person_type": "investor",
                "investor": _prune({
                    "domains": _values(p, "firm_domains"), "locations": _locations(p, seen, "firm_locations"),
                    "deals": _prune({
                        **_industries(p, seen), "portfolio_locations": _locations(p, seen, "portfolio_locations"),
                        "portfolio_employee_count": _enum(p, "portfolio_sizes", SIZES), "financing_types": _stages(p),
                        "size_min": _amount(p, "min_amount_usd"), "size_max": _amount(p, "max_amount_usd"),
                        "date_start": start, "date_end": end, "investment_type": kind,
                        "only_lead_deals": True if p.get("only_lead_deals") else None, **_matching(p), **_semantic(p)})})}
    return "POST", ENDPOINTS[capability][0], {**_prune(body), **_paging(capability, p)}, seen


def _data(response: RawProviderResponse) -> dict:
    data = response.payload.get("data") if isinstance(response.payload, dict) else None
    return data if isinstance(data, dict) else {}


def _rows(capability: str, response: RawProviderResponse) -> list[dict]:
    data = _data(response)
    if capability == "investor.profile":
        return [data["investor"]] if isinstance(data.get("investor"), dict) else []
    if capability == "funding.round_investors":
        rows = [*(data.get("investors") or []), *(data.get("angel_investors") or [])]
    else:
        rows = data.get(ROWS[capability])
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _date(value) -> str:
    return str(value)[:10] if value else ""


def _stage(deal: dict) -> str:
    """The round in funding.rounds' words. The raw type rides along as round_type."""
    kind = str(deal.get("type") or deal.get("round_type") or "").removeprefix("HYBRID_")
    pre = bool(deal.get("pre"))
    if kind == "SEED":
        return "pre_seed" if pre else "seed"
    if kind == "SERIES_A":
        return "pre_a" if pre else "series_a"
    if kind in ("SERIES_B", "SERIES_C"):
        return kind.lower()
    if kind.startswith("SERIES_"):
        return "series_d_plus"
    return STAGE_OF_TYPE.get(kind, "other" if kind else "")


def _sources(deal: dict) -> list[dict]:
    return [{"url": a.get("link") or "", "published": _date(a.get("date")), "primary": bool(a.get("is_primary"))}
            for a in deal.get("articles") or [] if isinstance(a, dict) and a.get("link")]


def _round(deal) -> dict | None:
    if not isinstance(deal, dict):
        return None
    words = deal.get("description") if isinstance(deal.get("description"), dict) else {}
    return {"id": deal.get("id") or "", "stage": _stage(deal), "round_type": deal.get("type") or "", "extension": bool(deal.get("extension")),
            "amount_usd": deal.get("total_round_raised"), "announced_on": _date(deal.get("date")),
            "description": words.get("short_description") or words.get("long_description") or "",
            "investor_ids": deal.get("investors") or [], "angel_investor_ids": deal.get("angel_investor_ids") or [],
            "sources": _sources(deal)}


def _place(location, part: str) -> str:
    node = location.get(part) if isinstance(location, dict) else None
    return (node.get("name") or "") if isinstance(node, dict) else ""


def _company(c: dict) -> dict:
    location = c.get("location")
    return {"id": c.get("id") or "", "name": c.get("name") or "", "domain": c.get("domain") or "", "linkedin_url": c.get("linkedin") or "",
            "crunchbase_url": c.get("crunchbase") or "", "twitter_url": c.get("twitter") or "",
            "description": c.get("short_description") or c.get("long_description") or "", "size": c.get("num_employees") or "",
            "founded_on": _date(c.get("founded_date")), "status": c.get("operating_status") or "", "ipo_status": c.get("ipo_status") or "",
            "acquired": bool(c.get("acquired")), "country": _place(location, "country"), "state": _place(location, "state"),
            "city": _place(location, "city"), "region": _place(location, "region") or c.get("region") or "",
            "industries": [i.get("name") for i in c.get("industries") or [] if isinstance(i, dict) and i.get("name")],
            "total_raised_usd": c.get("total_raised"), "rounds_count": c.get("num_funding_rounds"), "investors_count": c.get("num_investors"),
            "valuation_usd": c.get("latest_valuation_usd"), "valuation_on": _date(c.get("latest_valuation_date")),
            "relevance": c.get("similarity"), "latest_round": _round(c.get("latest_deal"))}


def _firm(f: dict) -> dict:
    return {"id": f.get("id") or "", "name": f.get("name") or "", "domain": f.get("domain") or "",
            "deals": f.get("deal_count"), "last_deal_on": _date(f.get("last_deal_date"))}


def _person(r: dict) -> dict:
    now = r.get("current_company") if isinstance(r.get("current_company"), dict) else {}
    h = r.get("investor_highlights") if isinstance(r.get("investor_highlights"), dict) else {}
    return {"id": r.get("id") or "", "name": r.get("name") or "", "title": r.get("title") or "", "linkedin_url": r.get("linkedin_url") or "",
            "twitter_url": r.get("twitter_url") or "", "crunchbase_url": r.get("crunchbase_url") or "", "location": r.get("location") or "",
            "country": r.get("country_code") or "", "about": r.get("about") or "", "is_founder": bool(r.get("is_founder")),
            "company": {"id": now.get("id") or "", "name": now.get("name") or "", "domain": now.get("domain") or ""},
            "is_investor": bool(r.get("is_investor")), "is_angel": bool(r.get("is_angel")), "has_led_a_round": bool(r.get("has_led_deal")),
            "firms": [_firm(f) for f in r.get("investment_firms") or [] if isinstance(f, dict)],
            "deals": h.get("total_deal_count"), "deals_led": h.get("lead_deal_count"), "deals_last_12_months": h.get("deal_count_last_12_months"),
            "last_deal_on": _date(h.get("most_recent_deal_date")), "top_industries": [i.get("name") for i in h.get("top_industries") or [] if isinstance(i, dict)],
            "matching_deals": r.get("filtered_deal_count"), "matching_leads": r.get("filtered_lead_count")}


def _investor(i: dict) -> dict:
    location = i.get("location")
    return {"id": i.get("id") or "", "name": i.get("name") or "", "domain": i.get("domain") or "", "website": i.get("website") or "",
            "linkedin_url": i.get("linkedin") or "", "crunchbase_url": i.get("crunchbase") or "", "description": i.get("description") or "",
            "size": i.get("num_employees") or "", "stage_focus": i.get("investment_stage") or "", "contact_email": i.get("contact_email") or "",
            "contact_phone": i.get("contact_phone") or "", "country": _place(location, "country"), "state": _place(location, "state"),
            "city": _place(location, "city"), "deals": i.get("total_deal_count"), "deals_led": i.get("lead_deal_count"),
            "deals_last_12_months": i.get("deal_count_last_12_months"), "deals_led_last_12_months": i.get("lead_deal_count_last_12_months"),
            "last_deal_on": _date(i.get("most_recent_deal_date")),
            "top_industries": [x.get("name") for x in i.get("top_industries") or [] if isinstance(x, dict)],
            "top_locations": [x.get("full_name") or x.get("name") for x in i.get("top_locations") or [] if isinstance(x, dict)],
            "top_stages": [x.get("type") for x in i.get("top_round_types") or [] if isinstance(x, dict)],
            "matching_deals": i.get("filtered_deal_count"), "matching_leads": i.get("filtered_lead_count")}


def _partner(p: dict) -> dict:
    return {"id": p.get("id") or "", "name": p.get("name") or "", "linkedin_url": p.get("linkedin") or "",
            "twitter_url": p.get("twitter") or "", "crunchbase_url": p.get("crunchbase") or ""}


def _round_firm(f: dict) -> dict:
    return {"id": f.get("id") or "", "name": f.get("name") or "", "lead": bool(f.get("lead_investor")), "round_type": f.get("financing_type") or "",
            "domain": f.get("domain") or "", "linkedin_url": f.get("linkedin") or "", "crunchbase_url": f.get("crunchbase") or "",
            "partners": [_partner(p) for p in f.get("personnel") or [] if isinstance(p, dict)]}


def _funded(c: dict) -> bool:
    deal = c.get("latest_deal") if isinstance(c.get("latest_deal"), dict) else {}
    return bool(c.get("total_raised") or c.get("num_funding_rounds") or deal.get("id") or deal.get("type"))


_ROUND_WORDS = {"SEED": "Seed", "SAFE": "SAFE", "CONVERTIBLE_NOTE": "Convertible Note", "EQUITY": "Equity", "PREFERRED": "Preferred",
                "SECONDARY_MARKET": "Secondary", "DEBT_FINANCING": "Debt Financing", "GRANT": "Grant",
                "NON_EQUITY_ASSISTANCE": "Non-equity Assistance", "CROWDFUNDING": "Crowdfunding",
                "INITIAL_COIN_OFFERING": "ICO", "FUNDING_ROUND": "Funding Round", "HYBRID": "Hybrid"}


def _round_words(deal: dict) -> str:
    """SERIES_A with pre → Pre-Series A, the way Apollo and LeadMagic name a round on this capability."""
    kind = str(deal.get("type") or deal.get("round_type") or "").removeprefix("HYBRID_")
    if not kind:
        return ""
    words = f"Series {kind.removeprefix('SERIES_')}" if kind.startswith("SERIES_") else _ROUND_WORDS.get(kind, kind.replace("_", " ").title())
    return ("Pre-" + words if deal.get("pre") else words) + (" Extension" if deal.get("extension") else "")


def _funding(c: dict) -> dict:
    """company.funding in the shape Apollo and LeadMagic return. Fundable names the latest round only and its
    investors by id only."""
    deal = c.get("latest_deal") if isinstance(c.get("latest_deal"), dict) else {}
    sources = _sources(deal)
    latest = {"type": _round_words(deal), "amount": deal.get("total_round_raised"), "date": _date(deal.get("date")),
              "id": deal.get("id") or "", "investor_ids": deal.get("investors") or [],
              "angel_investor_ids": deal.get("angel_investor_ids") or [], "sources": sources}
    rounds = [{"type": latest["type"], "amount": latest["amount"], "currency": "USD", "date": latest["date"], "investors": [],
               "news_url": next((s["url"] for s in sources if s["primary"]), sources[0]["url"] if sources else "")}] if deal else []
    location = c.get("location")
    return {"company": {"name": c.get("name") or "", "domain": c.get("domain") or "", "founded": int(_date(c.get("founded_date"))[:4]) if _date(c.get("founded_date"))[:4].isdigit() else None,
                        "location": {"city": _place(location, "city"), "state": _place(location, "state"), "country": _place(location, "country")},
                        "ownership": "public" if c.get("ipo_status") == "public" else "", "followers": None, "id": c.get("id") or ""},
            "total_funding": c.get("total_raised"), "revenue": None, "latest_round": latest, "funding_rounds": rounds,
            "rounds_count": c.get("num_funding_rounds"), "investors_count": c.get("num_investors"),
            "valuation_usd": c.get("latest_valuation_usd"), "investors": [], "lead_investors": [], "ceo": {}, "competitors": [],
            "note": "Fundable lists the latest round only, its investors by id."}


ROW_SHAPES = {"funding.companies": _company, "funding.people": _person, "investor.search": _investor, "investor.people": _person}


class FundableAdapter:
    provider_slug = "fundable"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"fundable does not serve {capability}.")
        unknown = [k for k in payload if k not in CAPABILITIES[capability]["input_schema"]["properties"]]
        if unknown:
            raise err("invalid_request", f"Unknown input field(s): {', '.join(unknown)}.")
        _request(capability, payload)
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING[capability]
        rows = _limit(payload) if capability in PER_ROW else 0
        return Quote(price_micro=pricing["base"] + pricing["per_result"] * rows)

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        if capability not in PER_ROW:
            return None
        return PRICING[capability]["base"] + PRICING[capability]["per_result"] * len(_rows(capability, response))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        took = lambda: int((time.monotonic() - started) * 1000)
        method, path, sent, seen = _request(capability, payload)
        try:
            if method == "POST":
                r = httpx.post(f"{API_BASE}{path}", json=sent, headers=_headers(), timeout=TIMEOUT)
            else:
                r = httpx.get(f"{API_BASE}{path}", params=sent, headers=_headers(), timeout=TIMEOUT)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "fundable timed out"}, took())
        body = parse_json(r)
        body["_page"], body["_page_size"], body["_filters"] = sent.get("page", 0), sent.get("page_size"), seen
        return RawProviderResponse(r.status_code, body, took())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        code = response.status_code
        body = response.payload if isinstance(response.payload, dict) else {}
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        detail = str(error.get("message") or body.get("error") or "")[:300]
        if code in (408, 504):
            return Outcome("provider_timeout", billable=False, detail="fundable timed out")
        if code == 429 and "usage limit" in detail.lower():
            return Outcome("provider_error", billable=False, detail="fundable's monthly semantic search limit is spent")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="fundable rate limit")
        if code == 401:
            return Outcome("provider_error", billable=False, detail="fundable rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="fundable account is out of credits")
        if code == 404:
            return Outcome("no_match", billable=False, detail="fundable has no record for this input")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"fundable HTTP {code}: {detail}" if detail else f"fundable HTTP {code}")
        if not _data(response):
            return Outcome("provider_error", billable=False, detail="fundable answered without data")
        rows = _rows(capability, response)
        if capability == "company.funding" and rows and not _funded(rows[0]):
            return Outcome("no_match", billable=False, detail="fundable holds the company but no funding round")
        if rows:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=False, detail="fundable has no rows for this input")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        rows = len(_rows(capability, response))
        meta = response.payload.get("meta") if isinstance(response.payload, dict) else None
        used = meta.get("credits_used") if isinstance(meta, dict) else None
        if rows and isinstance(used, (int, float)) and not isinstance(used, bool) and used > 0:
            return round(used * CREDIT_USD * 1_000_000), "measured"
        billed = rows if capability in PER_ROW else min(rows, 1)
        return round(billed * CREDIT_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        rows = _rows(capability, response)
        data = _data(response)
        if capability == "investor.profile":
            return {"investor": _investor(rows[0]) if rows else None, "provider_items": len(rows)}
        if capability == "company.funding":
            return _funding(rows[0]) if rows else {}
        if capability == "funding.round_investors":
            return {"investors": [_round_firm(f) for f in data.get("investors") or [] if isinstance(f, dict)],
                    "angels": [_partner(a) for a in data.get("angel_investors") or [] if isinstance(a, dict)],
                    "provider_items": len(rows)}
        meta = response.payload.get("meta") if isinstance(response.payload.get("meta"), dict) else {}
        total = meta.get("total_count")
        page, size = response.payload.get("_page") or 0, response.payload.get("_page_size") or len(rows)
        more = bool(rows) and isinstance(total, int) and (page + 1) * size < total
        return {ROWS[capability]: [ROW_SHAPES[capability](r) for r in rows], "total": total, "next_cursor": str(page + 1) if more else "",
                "has_more": more, "filters": response.payload.get("_filters") or [], "provider_items": len(rows)}
