"""Aviato on Firecrawl's Alexandria (2026-11-26): company.funding, one company's whole round history.

  company.funding → POST api.firecrawl.dev/v2/scrape
                    {"alexandria": {"provider": "aviato", "capability": "companies/funding-rounds",
                                    "options": {"website": <domain>, "perPage": 25, "page": 0}}}"""

import time

import httpx

from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json
from .firecrawl import API_BASE as FIRECRAWL_BASE
from .firecrawl import CREDIT_USD

TIMEOUT_S = 45
CALL_CREDITS = 10
PER_PAGE = 25

ENDPOINTS: dict[str, list[str]] = {"company.funding": ["alexandria:aviato/companies/funding-rounds"]}
PRICING: dict[str, dict[str, int]] = {"company.funding": {"base": price(CALL_CREDITS * CREDIT_USD), "per_result": 0}}
VERIFIED: set[str] = {"company.funding"}

NOT_FUNDING_STAGES = ("accelerator", "incubator", "non equity", "non-equity")


def _clean_domain(value) -> str:
    d = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0].split("?")[0]


def _item(got: dict) -> dict:
    """Live Alexandria nests the answer at data.alexandria[i] = {provider, capability, creditsCost,
    data | error}; its docs show it flat."""
    data = got.get("data")
    if isinstance(data, dict) and isinstance(data.get("alexandria"), list):
        items = [i for i in data["alexandria"] if isinstance(i, dict)]
        return next((i for i in items if i.get("provider") == "aviato"), items[0] if items else {})
    return got


def _names(rows) -> list[str]:
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            name = r.get("name") or r.get("fullName") or " ".join(x for x in (r.get("firstName"), r.get("lastName")) if x)
            if name and name not in out:
                out.append(str(name))
    return out


def _is_funding(r: dict) -> bool:
    if isinstance(r.get("moneyRaised"), (int, float)) and r["moneyRaised"] > 0:
        return True
    stage = f"{r.get('stage') or ''} {r.get('name') or ''}".lower()
    return not any(word in stage for word in NOT_FUNDING_STAGES)


def _rows(response: RawProviderResponse) -> list[dict]:
    data = response.payload.get("data") if isinstance(response.payload, dict) else None
    rows = data.get("fundingRounds") if isinstance(data, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _round(r: dict) -> dict:
    money = r.get("moneyRaised")
    leads = _names(r.get("leadCompanyInvestorList")) + _names(r.get("leadPersonInvestorList"))
    others = _names(r.get("companyInvestorList")) + _names(r.get("personInvestorList"))
    return {"type": r.get("stage") or "", "amount": money if isinstance(money, (int, float)) else None, "currency": "USD",
            "date": str(r.get("announcedOn") or "")[:10], "investors": leads + [n for n in others if n not in leads],
            "lead_investors": leads, "valuation": r.get("valuation") if isinstance(r.get("valuation"), (int, float)) else None,
            "news_url": ""}


def _company_name(rows: list[dict]) -> str:
    """Aviato names a round "Series A - Vegapay": the company is after the last dash."""
    for r in rows:
        name = str(r.get("name") or "")
        if " - " in name:
            return name.rsplit(" - ", 1)[1].strip()
    return ""


class AviatoAdapter:
    provider_slug = "aviato"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"aviato does not serve {capability}.")
        if "." not in _clean_domain(payload.get("domain")):
            raise err("invalid_request", "domain must be a company website, e.g. stripe.com.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        took = lambda: int((time.monotonic() - started) * 1000)
        domain = _clean_domain(payload.get("domain"))
        body = {"alexandria": {"provider": "aviato", "capability": "companies/funding-rounds",
                               "options": {"website": domain, "perPage": PER_PAGE, "page": 0}}}
        headers = {"Authorization": f"Bearer {get_settings().firecrawl_api_key}", "Content-Type": "application/json"}
        try:
            r = httpx.post(f"{FIRECRAWL_BASE}/scrape", json=body, headers=headers, timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "aviato timed out"}, took())
        except httpx.HTTPError as e:
            return RawProviderResponse(502, {"error": f"firecrawl unreachable: {e.__class__.__name__}"}, took())
        got = parse_json(r)
        if r.status_code >= 400 or got.get("success") is False:
            return RawProviderResponse(r.status_code if r.status_code >= 400 else 502,
                                       {"error": str(got.get("error") or f"firecrawl HTTP {r.status_code}")[:300]}, took())
        item = _item(got)
        problem = item.get("error") if isinstance(item.get("error"), dict) else None
        status = int(problem.get("status") or 502) if problem else 200
        out = {"creditsCost": item.get("creditsCost"), "data": item.get("data"), "_domain": domain}
        if problem:
            out["error"] = str(problem.get("message") or problem.get("code") or "aviato error")[:300]
        return RawProviderResponse(status, out, took())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        code = response.status_code
        detail = str((response.payload or {}).get("error") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="aviato timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="aviato rate limit")
        if code in (401, 402, 403):
            return Outcome("provider_error", billable=False, detail=f"firecrawl refused the call: {detail or code}")
        if code == 404:
            return Outcome("no_match", billable=False, detail="aviato has no record for this company")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"aviato HTTP {code}: {detail}" if detail else f"aviato HTTP {code}")
        data = response.payload.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("fundingRounds"), list):
            return Outcome("provider_error", billable=False, detail="aviato answered without fundingRounds")
        if any(_is_funding(r) for r in _rows(response)):
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=False, detail="aviato lists no funding round for this company")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        reported = (response.payload or {}).get("creditsCost")
        if isinstance(reported, (int, float)) and not isinstance(reported, bool):
            return round(reported * CREDIT_USD * 1_000_000), "measured"
        if response.status_code == 200 and isinstance((response.payload or {}).get("data"), dict):
            return round(CALL_CREDITS * CREDIT_USD * 1_000_000), "estimated"
        return 0, "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        all_rows = _rows(response)
        rows = sorted((r for r in all_rows if _is_funding(r)), key=lambda r: str(r.get("announcedOn") or ""), reverse=True)
        rounds = [_round(r) for r in rows]
        latest = rounds[0] if rounds else {}
        data = response.payload.get("data") if isinstance(response.payload.get("data"), dict) else {}
        total = data.get("totalResults")
        amounts = [r["amount"] for r in rounds if r["amount"]]
        return {"company": {"name": _company_name(all_rows), "domain": response.payload.get("_domain") or "", "founded": None,
                            "location": {"city": "", "state": "", "country": ""}, "ownership": "", "followers": None},
                "total_funding": sum(amounts) if amounts else None, "revenue": None,
                "latest_round": {"type": latest.get("type", ""), "amount": latest.get("amount"), "date": latest.get("date", ""),
                                 "valuation": latest.get("valuation")},
                "funding_rounds": rounds, "rounds_count": total if isinstance(total, int) else len(all_rows),
                "investors": sorted({n for r in rounds for n in r["investors"]}),
                "lead_investors": sorted({n for r in rounds for n in r["lead_investors"]}),
                "ceo": {}, "competitors": [],
                "note": "total_funding is the sum of the rounds on record with an amount."
                        + (f" Aviato holds {total} rounds; the first {PER_PAGE} are here." if isinstance(total, int) and total > PER_PAGE else "")}
