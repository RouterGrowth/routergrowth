"""Resolve employer identity before LinkedIn search; validate every current role."""

import re
import time
from urllib.parse import quote, unquote, urlsplit

import httpx

from ..errors import err
from .base import RawProviderResponse

BASE = "https://api.apify.com/v2"
COMPANY_ACTOR = "harvestapi~linkedin-company"
SEARCH_ACTOR = "harvestapi~linkedin-profile-search"
RESOLUTION_BUDGET = 0.0
SEARCH_PAGE_USD = 0.0


def company_url(value):
    try:
        u = urlsplit(str(value).strip())
        if u.scheme not in ("http", "https") or not (u.hostname == "linkedin.com" or (u.hostname or "").endswith(".linkedin.com")):
            return ""
        m = re.fullmatch(r"/company/([^/\s]+)/?", u.path)
        slug = unquote(m[1]).lower() if m else ""
        if not slug or slug in (".", "..") or re.search(r"[/\\\s?#]", slug):
            return ""
        return "https://www.linkedin.com/company/" + quote(slug, safe="-._~&")
    except ValueError:
        return ""


def domain(value):
    try:
        s = str(value).strip().lower()
        u = urlsplit(s if "://" in s else "https://" + s)
        h = (u.hostname or "").removeprefix("www.").rstrip(".")
        return h if re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", h) and not u.username else ""
    except ValueError:
        return ""


def _name(value):
    words = re.sub(r"[^\w\s]", " ", str(value).casefold().replace("&", " and ")).split()
    while words and words[-1] in {"inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation"}:
        words.pop()
    return " ".join(words)


def targets(payload):
    companies = payload.get("companies") or []
    domains = payload.get("company_domains") or []
    for field, values in (("companies", companies), ("company_domains", domains)):
        if not isinstance(values, list) or len(values) > 50 or any(not isinstance(v, str) or not v.strip() for v in values):
            raise err("invalid_request", f"{field} must contain at most 50 non-empty strings.")
    if companies and domains and len(companies) != len(domains):
        raise err("provider_not_available", "The LinkedIn route needs companies and company_domains paired in the same order, or either list alone.")
    if any(not domain(d) for d in domains):
        raise err("invalid_request", "company_domains must contain valid employer domains.")
    return [{"name": companies[i].strip() if companies else "",
             "domain": domain(domains[i]) if domains else ""}
            for i in range(max(len(companies), len(domains)))]


def resolution_budget(payload):
    return RESOLUTION_BUDGET * len(targets(payload))


def _identity(row):
    url = company_url(row.get("linkedinUrl") or row.get("companyLinkedinUrl"))
    ident = str(row.get("id") or row.get("companyId") or "")
    if not ident.isdigit():
        ident = url.rsplit("/", 1)[-1] if url and url.rsplit("/", 1)[-1].isdigit() else ""
    return {"name": row.get("name") or "", "linkedin_url": url,
            "id": ident, "domain": domain(row.get("website") or "")}


def resolve(target, rows):
    matches = {}
    requested_url = company_url(target["name"])
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = _identity(row)
        if not item["linkedin_url"]:
            continue
        if target["domain"]:
            if item["domain"] != target["domain"]:
                continue
        elif not requested_url and _name(item["name"]) != _name(target["name"]):
            continue
        matches[item["id"] or item["linkedin_url"]] = item
    return next(iter(matches.values())) if len(matches) == 1 else None


def _role_identity(role):
    company = role.get("company") if isinstance(role.get("company"), dict) else {}
    url = company_url(role.get("companyLinkedinUrl") or company.get("linkedinUrl"))
    ident = str(role.get("companyId") or company.get("id") or "")
    if not ident and url and url.rsplit("/", 1)[-1].isdigit():
        ident = url.rsplit("/", 1)[-1]
    return ident, url


def matches_role(role, employer):
    ident, url = _role_identity(role)
    if ident and employer["id"]:
        return ident == employer["id"]
    return bool(url and url == employer["linkedin_url"])


def _ended(value):
    if not value:
        return False
    if isinstance(value, dict):
        if value.get("year") or value.get("month") or value.get("day"):
            return True
        value = value.get("text") or ""
    return str(value).strip().casefold() not in ("", "present", "current", "now")


def current_roles(item):
    current = item.get("currentPosition") or []
    if isinstance(current, dict):
        current = [current]
    if not isinstance(current, list):
        current = []
    ongoing = []
    for exp in item.get("experience") or []:
        if not isinstance(exp, dict):
            continue
        dates = exp.get("dateRange") if isinstance(exp.get("dateRange"), dict) else {}
        explicit = (exp.get("isCurrent") is True or ("endDate" in exp and not _ended(exp["endDate"]))
                    or ("end" in dates and not _ended(dates["end"])))
        if explicit and not _ended(exp.get("endDate")) and not _ended(dates.get("end")):
            ongoing.append(exp)
    roles = []
    seen = set()
    for role in current + ongoing:
        if not isinstance(role, dict):
            continue
        dates = role.get("dateRange") if isinstance(role.get("dateRange"), dict) else {}
        if _ended(role.get("endDate")) or _ended(dates.get("end")):
            continue
        role = dict(role)
        if not (role.get("title") or role.get("position")):
            ident, url = _role_identity(role)
            for exp in ongoing:
                eid, eurl = _role_identity(exp)
                if (ident and eid and ident == eid) or (url and eurl == url):
                    role["title"] = exp.get("title") or exp.get("position") or ""
                    break
        ident, url = _role_identity(role)
        role_key = (ident or url or str(role.get("companyName") or role.get("company") or ""),
                    str(role.get("title") or role.get("position") or "").strip().casefold())
        if role_key in seen:
            continue
        seen.add(role_key)
        roles.append(role)
    return roles


def filter_people(items, employers):
    kept, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            continue
        roles = current_roles(item)
        match = next(((role, employer) for role in roles for employer in employers
                      if matches_role(role, employer)), None)
        if employers and match is None:
            continue
        key = str(item.get("linkedinUrl") or item.get("profileUrl") or item.get("id") or "").rstrip("/").casefold()
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        item = {**item, "currentPosition": roles}
        if match:
            item["_matched_position"], item["_matched_employer"] = match
        kept.append(item)
    return kept


def execute(payload, token, build, timeout=180):
    started = time.monotonic()
    employers = []
    metadata = {"resolution_cost_micro": 0, "search_started": False, "raw_items": 0,
                "search_cost_micro": 0}

    def response(status, **body):
        return RawProviderResponse(status, {**metadata, **body}, int((time.monotonic() - started) * 1000))

    def call(actor, body, cap):
        return httpx.post(f"{BASE}/acts/{actor}/run-sync-get-dataset-items",
                          params={"token": token, "timeout": timeout, "format": "json", **({"maxTotalChargeUsd": cap} if cap else {})},
                          json=body, timeout=timeout + 30)

    try:
        for target in targets(payload):
            url = company_url(target["name"])
            searches = list(dict.fromkeys(s for s in (target["domain"], target["name"]) if s))
            body = {"companies": [url]} if url else {"searches": searches}
            metadata["resolution_cost_micro"] += round(RESOLUTION_BUDGET * 1e6)
            r = call(COMPANY_ACTOR, body, RESOLUTION_BUDGET)
            if r.status_code >= 400:
                return response(r.status_code, error="Employer resolution failed.")
            rows = r.json()
            if not isinstance(rows, list):
                return response(502, error="Employer resolution returned an unexpected response.")
            metadata["resolution_cost_micro"] += round(min(RESOLUTION_BUDGET, 0.0 + 0.0 * len(rows)) * 1e6) - round(RESOLUTION_BUDGET * 1e6)
            employer = resolve(target, rows)
            spent = min(RESOLUTION_BUDGET, 0.0 + 0.0 * len(rows))
            remaining = round(RESOLUTION_BUDGET - spent, 6)
            if employer is None and target["domain"] and remaining >= 0.003:
                metadata["resolution_cost_micro"] += round(remaining * 1e6)
                r = call("harvestapi~linkedin-company-search",
                         {"searchQuery": _name(target["name"]) or target["domain"],
                          "maxItems": 5, "scraperMode": "full"}, remaining)
                if r.status_code >= 400:
                    return response(r.status_code, error="Employer candidate search failed.")
                candidates = r.json()
                if not isinstance(candidates, list):
                    return response(502, error="Employer candidate search returned an unexpected response.")
                metadata["resolution_cost_micro"] += round(min(remaining, 0.0 + 0.0 * len(candidates)) * 1e6) - round(remaining * 1e6)
                employer = resolve(target, rows + candidates)
            if employer is None:
                return response(200, items=[], resolution_failed=True)
            employers.append(employer)
        search_payload = {**payload, "companies": [e["linkedin_url"] for e in employers]}
        n = int(payload.get("limit") or 25)
        spend = SEARCH_PAGE_USD * (-(-n // 25)) + (0.0 * n if payload.get("detail", "full") != "short" else 0)
        metadata["search_started"] = True
        metadata["search_cost_micro"] = round(spend * 1e6)
        r = call(SEARCH_ACTOR, build(search_payload), round(spend + SEARCH_PAGE_USD + 0.0, 6))
        if r.status_code >= 400:
            return response(r.status_code, error="LinkedIn people search failed.")
        items = r.json()
        if not isinstance(items, list):
            return response(502, error="LinkedIn people search returned an unexpected response.")
        metadata["raw_items"] = len(items)
        metadata["search_cost_micro"] = round((SEARCH_PAGE_USD * max(1, -(-len(items) // 25))
                                              + (0.0 * len(items) if payload.get("detail", "full") != "short" else 0)) * 1e6)
        kept = filter_people(items, employers)
        return response(200, items=kept, resolved_employers=employers,
                        filtered_items=len(items) - len(kept))
    except httpx.TimeoutException:
        return response(408, error="LinkedIn employer lookup or search timed out.")
    except (httpx.HTTPError, ValueError):
        return response(502, error="LinkedIn employer lookup or search returned an invalid response.")
