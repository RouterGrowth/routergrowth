"""Live LeadMagic adapter (2026-09-01): the contact and company backbone.

  contact.find    → POST /v1/people/email-finder
                    charged by the provider only on a valid hit; a miss is free
  contact.verify  → POST /v1/people/email-validation
                    valid / invalid are paid verdicts; unknown is free
  company.enrich  → POST /v1/companies/company-search
                    charged only on a match"""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret

API_BASE = "https://api.leadmagic.io/v1"
TIMEOUT_S = 45

CREDIT_USD = 0.0

ENDPOINTS: dict[str, list[str]] = {
    "contact.find": ["/people/email-finder"],
    "contact.verify": ["/people/email-validation"],
    "company.enrich": ["/companies/company-search"],
    "contact.phone": ["/people/mobile-finder"],
    "company.jobs": ["/jobs/jobs-finder"],
}

CREDITS: dict[str, float] = {"contact.find": 1.0, "contact.verify": 0.25, "company.enrich": 1.0,
                             "contact.phone": 5.0, "company.jobs": 1.0}
DEFAULT_JOBS = 10

VERIFIED: set[str] = set(ENDPOINTS)

PRICING: dict[str, dict[str, int]] = {
    cap: ({"base": 0, "per_result": per_result(credits * CREDIT_USD)} if cap == "company.jobs"
          else {"base": price(credits * CREDIT_USD), "per_result": 0})
    for cap, credits in CREDITS.items()}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _find_body(p: dict) -> dict:
    return {"first_name": str(p["first_name"]).strip(), "last_name": str(p["last_name"]).strip(),
            "domain": _clean_domain(p["company_domain"])}


def _verify_body(p: dict) -> dict:
    return {"email": str(p["email"]).strip().lower()}


def _enrich_body(p: dict) -> dict:
    return {"company_domain": _clean_domain(p["domain"])}


def _phone_body(p: dict) -> dict:
    if p.get("profile_url"):
        return {"profile_url": str(p["profile_url"]).strip()}
    return {"work_email": str(p["email"]).strip().lower()}


def _jobs_body(p: dict) -> dict:
    body: dict = {"per_page": max(1, min(int(p.get("limit") or DEFAULT_JOBS), 50)), "page": 1}
    if p.get("company"):
        c = str(p["company"]).strip()
        body["company_website" if "." in c and " " not in c else "company_name"] = _clean_domain(c) if "." in c and " " not in c else c
    if p.get("query"):
        body["job_title"] = str(p["query"]).strip()
    if p.get("location"):
        body["location"] = str(p["location"]).strip()
    posted = str(p.get("posted_within") or "").lower()
    days = {"24h": 1, "week": 7, "month": 30}.get(posted)
    if days:
        body["posted_within"] = days
    return body


BUILDERS = {"contact.find": _find_body, "contact.verify": _verify_body, "company.enrich": _enrich_body,
            "contact.phone": _phone_body, "company.jobs": _jobs_body}


def paths_for(capability: str) -> list[str]:
    return ENDPOINTS[capability]


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


class LeadMagicAdapter:
    provider_slug = "leadmagic"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request",
                      f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"leadmagic does not serve {capability}.")
        if capability == "contact.verify" and "@" not in str(payload["email"]):
            raise err("invalid_request", "email must contain an @.")
        if capability == "contact.phone" and not (payload.get("profile_url") or payload.get("email")):
            raise err("invalid_request", "contact.phone needs a profile_url or an email.")
        if capability == "company.jobs" and not (payload.get("company") or payload.get("query")):
            raise err("invalid_request", "company.jobs needs a company or a query.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING.get(capability)
        if not pricing:
            return Quote(price_micro=self.price_micro)
        n = max(1, min(int(payload.get("limit") or DEFAULT_JOBS), 50)) if capability == "company.jobs" else 0
        return Quote(price_micro=pricing["base"] + pricing["per_result"] * n)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        key = get_settings().leadmagic_api_key
        path = ENDPOINTS[capability][0]
        started = time.monotonic()
        try:
            r = httpx.post(f"{API_BASE}{path}", json=BUILDERS[capability](payload),
                           headers={"X-API-Key": key, "Content-Type": "application/json"},
                           timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            duration = int((time.monotonic() - started) * 1000)
            return RawProviderResponse(status_code=408, payload={"error": "leadmagic timed out"},
                                       duration_ms=duration)
        duration = int((time.monotonic() - started) * 1000)
        try:
            body = r.json() if r.content else {}
        except ValueError:
            body = {"raw": r.text[:500]}
        if not isinstance(body, dict):
            body = {"raw": body}
        return RawProviderResponse(status_code=r.status_code, payload=body, duration_ms=duration)

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body = response.payload
        code = response.status_code
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                           detail=str(_first(body, "message", "error") or "no result")[:200])
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="leadmagic timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="leadmagic rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False,
                           detail="leadmagic rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False,
                           detail="leadmagic platform account is out of credits")
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False,
                           detail=f"leadmagic HTTP {code}: {str(_first(body, 'message', 'error') or '')[:160]}")
        if capability == "contact.find":
            if body.get("status") == "valid" and body.get("email"):
                return Outcome("succeeded", billable=True)
            return no_match
        if capability == "contact.verify":
            if body.get("email_status") in ("valid", "invalid"):
                return Outcome("succeeded", billable=True)
            return no_match
        if capability == "company.enrich":
            if _first(body, "companyName", "company_name"):
                return Outcome("succeeded", billable=True)
            return no_match
        if capability == "contact.phone":
            return Outcome("succeeded", billable=True) if body.get("mobile_number") else no_match
        if capability == "company.jobs":
            jobs = _job_rows(body)
            return Outcome("succeeded", billable=True) if jobs else no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """company.jobs pays per job returned (LeadMagic bills 1 credit a job), not per job asked."""
        if capability != "company.jobs":
            return None
        body = response.payload if isinstance(response.payload, dict) else {}
        return PRICING["company.jobs"]["per_result"] * len(_job_rows(body))

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        """credits_consumed is exact; the dollar value depends on the plan (CREDIT_USD)."""
        b = response.payload if isinstance(response.payload, dict) else {}
        credits = b.get("credits_consumed")
        if credits is None:
            return (0, "estimated") if response.status_code >= 400 else (None, None)
        return round(float(credits) * CREDIT_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if capability == "contact.find":
            return {
                "email": b.get("email") or "",
                "status": b.get("status") or "",
                "employment_verified": b.get("employment_verified"),
                "mx_provider": b.get("mx_provider") or "",
                "has_mx": b.get("has_mx"),
                "person": {"first_name": b.get("first_name") or "", "last_name": b.get("last_name") or ""},
                "company": {"domain": b.get("domain") or "", "name": b.get("company_name") or "",
                            "industry": b.get("company_industry") or "",
                            "size": b.get("company_size") or "",
                            "profile_url": b.get("company_profile_url") or ""},
                "credits_consumed": b.get("credits_consumed"),
            }
        if capability == "contact.verify":
            loc = b.get("company_location") or {}
            return {
                "email": b.get("email") or "",
                "status": b.get("email_status") or "",
                "catch_all": b.get("is_domain_catch_all"),
                "mx_provider": b.get("mx_provider") or "",
                "mx_record": b.get("mx_record") or "",
                "security_gateway": b.get("mx_security_gateway"),
                "company": {"name": b.get("company_name") or "", "industry": b.get("company_industry") or "",
                            "size": b.get("company_size") or "", "founded": b.get("company_founded"),
                            "type": b.get("company_type") or "",
                            "linkedin_url": b.get("company_linkedin_url") or "",
                            "location": {"city": loc.get("city") or "", "state": loc.get("state") or "",
                                         "country": loc.get("country") or ""}},
                "credits_consumed": b.get("credits_consumed"),
            }
        if capability == "contact.phone":
            return {"phone": b.get("mobile_number") or "", "type": "mobile",
                    "profile_url": b.get("profile_url") or "", "email": b.get("email") or "",
                    "credits_consumed": b.get("credits_consumed")}
        if capability == "company.jobs":
            jobs = []
            for j in _job_rows(b):
                company = j.get("company") if isinstance(j.get("company"), dict) else {}
                loc = j.get("location")
                jobs.append({"title": j.get("title") or "", "company": company.get("name") or "",
                             "company_url": company.get("website_url") or company.get("website") or "",
                             "company_linkedin": company.get("linkedin_url") or "",
                             "location": loc if isinstance(loc, str) else (loc or {}).get("name", "") if isinstance(loc, dict) else "",
                             "posted_at": _first(j, "published_at", "published") or "",
                             "url": _first(j, "application_url", "url") or "",
                             "employment_type": ", ".join(j.get("types") or []) if isinstance(j.get("types"), list) else str(j.get("types") or ""),
                             "experience_level": j.get("experience_level") or "",
                             "remote": j.get("has_remote") if j.get("has_remote") is not None else j.get("remote"),
                             "description": str(j.get("description") or "")[:1500]})
            return {"jobs": jobs, "total": b.get("total_count"), "provider_items": len(jobs),
                    "credits_consumed": b.get("credits_consumed")}
        if capability == "company.enrich":
            hq = b.get("headquarters") or {}
            return {
                "company": {"name": _first(b, "companyName", "company_name") or "",
                            "domain": b.get("company_domain") or "",
                            "description": b.get("description") or "",
                            "profile_url": _first(b, "b2b_profile_url", "linkedin_url") or "",
                            "logo_url": b.get("logo_url") or "",
                            "id": b.get("companyId")},
                "industry": b.get("industry") or "",
                "employee_range": _first(b, "employeeRange", "employee_range") or "",
                "employee_count": _first(b, "employeeCount", "employee_count"),
                "founded": b.get("founded"),
                "location": {"city": hq.get("city") or "", "state": hq.get("state") or "",
                             "country": hq.get("country") or ""},
                "revenue": b.get("revenue") or "",
                "funding": b.get("funding") or "",
                "followers": b.get("followerCount"),
                "specialties": b.get("specialties") or [],
                "competitors": b.get("competitors") or [],
                "credits_consumed": b.get("credits_consumed"),
            }
        return {"raw": b}


def _job_rows(body: dict) -> list[dict]:
    for key in ("jobs", "results", "data"):
        rows = body.get(key)
        if isinstance(rows, list):
            return [r for r in rows if isinstance(r, dict)]
    return []
