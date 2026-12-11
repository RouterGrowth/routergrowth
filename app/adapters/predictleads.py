"""Live PredictLeads adapter (2026-09-01): structured company signals.

  company.signals      → job openings + financing events + news events for a
                         domain, merged into one dated signal list
  company.jobs         → /companies/{domain}/job_openings
  company.funding      → /companies/{domain}/financing_events
  company.technologies → /companies/{domain}/technology_detections"""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://predictleads.com/api/v3"
TIMEOUT_S = 45
COST_USD = 0.0
DEFAULT_LIMIT = 20

ENDPOINTS: dict[str, list[str]] = {
    "company.signals": ["/companies/{domain}/job_openings", "/companies/{domain}/financing_events",
                        "/companies/{domain}/news_events"],
    "company.jobs": ["/companies/{domain}/job_openings"],
    "company.funding": ["/companies/{domain}/financing_events"],
    "company.technologies": ["/companies/{domain}/technology_detections"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {
    "company.signals": {"base": price(0 * COST_USD), "per_result": 0},
    "company.jobs": {"base": price(COST_USD), "per_result": 0},
    "company.funding": {"base": price(COST_USD), "per_result": 0},
    "company.technologies": {"base": price(COST_USD), "per_result": 0},
}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _rows(body: dict) -> list[dict]:
    data = body.get("data")
    return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []


def _attrs(row: dict) -> dict:
    return row.get("attributes") or {}


class PredictLeadsAdapter:
    provider_slug = "predictleads"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"predictleads does not serve {capability}.")
        if not _clean_domain(payload.get("domain") or ""):
            raise err("invalid_request", "domain is required.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        s = get_settings()
        headers = {"X-Api-Key": s.predictleads_api_key, "X-Api-Token": s.predictleads_api_token,
                   "Accept": "application/json"}
        domain = _clean_domain(payload["domain"])
        limit = max(1, min(int(payload.get("limit") or DEFAULT_LIMIT), 100))
        started = time.monotonic()
        responses = []
        status = 200
        try:
            for path in ENDPOINTS[capability]:
                r = httpx.get(f"{API_BASE}{path.format(domain=domain)}", params={"limit": limit},
                              headers=headers, timeout=TIMEOUT_S)
                responses.append({"path": path, "http_status": r.status_code, "body": parse_json(r)})
                if r.status_code >= 400 and r.status_code != 404:
                    status = r.status_code
                    break
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "predictleads timed out", "responses": responses},
                                       int((time.monotonic() - started) * 1000))
        return RawProviderResponse(status, {"responses": responses}, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        code = response.status_code
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="predictleads timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="predictleads rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="predictleads rejected the platform credentials")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"predictleads HTTP {code}")
        rows = [r for resp in response.payload.get("responses", []) for r in _rows(resp.get("body") or {})]
        if rows:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                       detail="predictleads has no records for this domain")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        n = len(response.payload.get("responses", [])) if isinstance(response.payload, dict) else 0
        return round(COST_USD * n * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        bodies = {r["path"]: r.get("body") or {} for r in response.payload.get("responses", [])}
        jobs = [_job(a) for a in map(_attrs, _rows(bodies.get("/companies/{domain}/job_openings", {})))]
        rounds = [_round(a) for a in map(_attrs, _rows(bodies.get("/companies/{domain}/financing_events", {})))]
        news = [_news(a) for a in map(_attrs, _rows(bodies.get("/companies/{domain}/news_events", {})))]
        if capability == "company.jobs":
            return {"jobs": jobs, "provider_items": len(jobs)}
        if capability == "company.funding":
            total = sum(r["amount"] or 0 for r in rounds)
            latest = rounds[0] if rounds else None
            return {"funding_rounds": rounds, "total_funding": total or None,
                    "latest_round": latest, "provider_items": len(rounds)}
        if capability == "company.technologies":
            techs = [{"name": a.get("technology_name") or a.get("name") or "", "category": a.get("category") or "",
                      "first_seen": a.get("first_seen_at") or ""}
                     for a in map(_attrs, _rows(bodies.get("/companies/{domain}/technology_detections", {})))]
            return {"technologies": techs, "provider_items": len(techs)}
        signals = ([{"type": "hiring", "title": j["title"], "observed_at": j["first_seen"], "url": j["url"],
                     "detail": j["location"]} for j in jobs]
                   + [{"type": "funding", "title": f"{r['type'] or 'Financing'} {r['amount'] or ''} {r['currency'] or ''}".strip(),
                       "observed_at": r["date"], "url": r["url"], "detail": ", ".join(r["investors"])} for r in rounds]
                   + [{"type": "news", "title": n["title"], "observed_at": n["published_at"], "url": n["url"],
                       "detail": ", ".join(n["categories"])} for n in news])
        signals.sort(key=lambda s: s["observed_at"] or "", reverse=True)
        return {"signals": signals, "counts": {"hiring": len(jobs), "funding": len(rounds), "news": len(news)},
                "provider_items": len(signals)}


def _job(a: dict) -> dict:
    return {"title": a.get("title") or "", "url": a.get("url") or "", "location": a.get("location") or "",
            "seniority": a.get("seniority") or "", "categories": a.get("categories") or [],
            "first_seen": a.get("first_seen_at") or "", "last_seen": a.get("last_seen_at") or "",
            "salary": a.get("salary") or ""}


def _round(a: dict) -> dict:
    return {"type": a.get("financing_type") or "", "amount": a.get("amount"), "currency": a.get("amount_currency") or "",
            "date": a.get("date") or a.get("first_seen_at") or "", "investors": a.get("investors") or [],
            "url": a.get("article_url") or ""}


def _news(a: dict) -> dict:
    return {"title": a.get("title") or "", "url": a.get("url") or "", "published_at": a.get("published_at") or "",
            "categories": a.get("categories") or [], "summary": a.get("summary") or ""}
