"""Live Hunter adapter (2026-09-01): finder, verifier and enrichment behind
one key.

  contact.find    → GET /v2/email-finder     (credit only when found)
  contact.verify  → GET /v2/email-verifier   (one verification credit)
  company.enrich  → GET /v2/companies/find   (domain → firmographics)
  person.enrich   → GET /v2/people/find      (email → profile; needs an email)"""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.hunter.io/v2"
TIMEOUT_S = 45
CREDIT_USD = 0.0
VERIFY_USD = 0.0
ENRICH_USD = 0.0

ENDPOINTS: dict[str, list[str]] = {
    "contact.find": ["/email-finder"],
    "contact.verify": ["/email-verifier"],
    "company.enrich": ["/companies/find"],
    "person.enrich": ["/people/find"],
}
VERIFIED: set[str] = set(ENDPOINTS)
PRICING: dict[str, dict[str, int]] = {
    "contact.find":   {"base": price(CREDIT_USD), "per_result": 0},
    "contact.verify": {"base": price(VERIFY_USD), "per_result": 0},
    "company.enrich": {"base": price(ENRICH_USD), "per_result": 0},
    "person.enrich":  {"base": price(ENRICH_USD), "per_result": 0},
}

_VERIFY_STATUS = {"valid": "valid", "invalid": "invalid", "accept_all": "catch_all",
                  "webmail": "risky", "disposable": "invalid", "unknown": "unknown"}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _params(capability: str, p: dict) -> dict:
    if capability == "contact.find":
        return {"domain": _clean_domain(p["company_domain"]),
                "first_name": str(p["first_name"]).strip(), "last_name": str(p["last_name"]).strip()}
    if capability == "contact.verify":
        return {"email": str(p["email"]).strip().lower()}
    if capability == "company.enrich":
        return {"domain": _clean_domain(p["domain"])}
    return {"email": str(p["email"]).strip().lower()}


def _error_detail(body: dict) -> str:
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return str(errors[0].get("details") or errors[0].get("id") or "")[:200]
    return str(body.get("message") or body.get("error") or "")[:200]


class HunterAdapter:
    provider_slug = "hunter"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"hunter does not serve {capability}.")
        if capability == "person.enrich" and not payload.get("email"):
            raise err("provider_not_available", "hunter enriches people from an email; none given.")
        if capability in ("contact.verify", "person.enrich") and "@" not in str(payload.get("email", "")):
            raise err("invalid_request", "email must contain an @.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING.get(capability)
        return Quote(price_micro=pricing["base"] if pricing else self.price_micro)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        params = {**_params(capability, payload), "api_key": get_settings().hunter_api_key}
        try:
            r = httpx.get(f"{API_BASE}{ENDPOINTS[capability][0]}", params=params, timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "hunter timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = _error_detail(body)
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no result")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="hunter timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="hunter usage limit reached")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="hunter rejected the platform credentials")
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"hunter HTTP {code}: {detail}")
        data = body.get("data") or {}
        if capability == "contact.find":
            return Outcome("succeeded", billable=True) if data.get("email") else no_match
        if capability == "contact.verify":
            status = (data.get("status") or "").lower()
            return Outcome("succeeded", billable=True) if status and status != "unknown" else no_match
        if capability == "company.enrich":
            return Outcome("succeeded", billable=True) if data.get("name") or data.get("domain") else no_match
        if capability == "person.enrich":
            name = (data.get("name") or {}).get("fullName") if isinstance(data.get("name"), dict) else None
            return Outcome("succeeded", billable=True) if name or data.get("employment") else no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code >= 400:
            return 0, "estimated"
        data = response.payload.get("data") or {}
        if capability == "contact.find":
            return (round(CREDIT_USD * 1_000_000) if data.get("email") else 0), "estimated"
        if capability == "contact.verify":
            return round(VERIFY_USD * 1_000_000), "estimated"
        return (round(ENRICH_USD * 1_000_000) if data else 0), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        data = response.payload.get("data") or {}
        if capability == "contact.find":
            ver = data.get("verification") or {}
            return {
                "email": data.get("email") or "",
                "status": {"valid": "valid", "accept_all": "catch_all"}.get(ver.get("status") or "", ver.get("status") or ""),
                "score": data.get("score"),
                "verified_at": ver.get("date") or "",
                "person": {"first_name": data.get("first_name") or "", "last_name": data.get("last_name") or "",
                           "position": data.get("position") or ""},
                "company": {"name": data.get("company") or "", "domain": data.get("domain") or ""},
                "sources": [s.get("uri") for s in (data.get("sources") or []) if isinstance(s, dict) and s.get("uri")][:10],
            }
        if capability == "contact.verify":
            raw = (data.get("status") or "").lower()
            return {
                "email": data.get("email") or "",
                "status": _VERIFY_STATUS.get(raw, raw),
                "provider_status": raw,
                "score": data.get("score"),
                "catch_all": data.get("accept_all"),
                "disposable": data.get("disposable"),
                "webmail": data.get("webmail"),
                "mx_records": data.get("mx_records"),
                "smtp_check": data.get("smtp_check"),
            }
        if capability == "company.enrich":
            metrics = data.get("metrics") or {}
            geo = data.get("geo") or {}
            return {
                "company": {"name": data.get("name") or "", "domain": data.get("domain") or "",
                            "description": data.get("description") or "",
                            "profile_url": f"https://www.linkedin.com/company/{(data.get('linkedin') or {}).get('handle')}"
                                           if (data.get("linkedin") or {}).get("handle") else "",
                            "logo_url": data.get("logo") or "", "type": data.get("type") or ""},
                "industry": (data.get("category") or {}).get("industry") or "",
                "employee_range": metrics.get("employees") or "",
                "employee_count": metrics.get("employeesCount"),
                "founded": data.get("foundedYear"),
                "location": {"city": geo.get("city") or "", "state": geo.get("state") or "",
                             "country": geo.get("country") or ""},
                "technologies": data.get("tech") or [],
            }
        name = data.get("name") if isinstance(data.get("name"), dict) else {}
        job = data.get("employment") or {}
        return {
            "person": {"full_name": name.get("fullName") or "", "first_name": name.get("givenName") or "",
                       "last_name": name.get("familyName") or "", "email": data.get("email") or "",
                       "headline": job.get("title") or "", "location": data.get("location") or "",
                       "linkedin_url": f"https://www.linkedin.com/in/{(data.get('linkedin') or {}).get('handle')}"
                                       if (data.get("linkedin") or {}).get("handle") else ""},
            "role_history": [{"title": job.get("title") or "", "company": job.get("name") or "",
                              "seniority": job.get("seniority") or "", "current": True}] if job else [],
            "company": {"name": job.get("name") or "", "domain": job.get("domain") or ""},
        }
