"""Live Findymail adapter (2026-09-19): finder, verifier and phone behind one key.

  contact.find    → POST /api/search/name     full name + company domain → verified work email
  contact.verify  → POST /api/verify          email → verified or not
  contact.phone   → POST /api/search/phone    LinkedIn profile URL → mobile number"""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://app.findymail.com"
TIMEOUT_S = 60

CREDIT_USD = 0.0
VERIFY_USD = 0.0
PHONE_CREDITS = 10

ENDPOINTS: dict[str, list[str]] = {
    "contact.find": ["/api/search/name"],
    "contact.verify": ["/api/verify"],
    "contact.phone": ["/api/search/phone"],
}
VERIFIED: set[str] = {"contact.find", "contact.verify"}
PRICING: dict[str, dict[str, int]] = {
    "contact.find": {"base": price(CREDIT_USD), "per_result": 0},
    "contact.verify": {"base": price(VERIFY_USD), "per_result": 0},
    "contact.phone": {"base": price(PHONE_CREDITS * CREDIT_USD), "per_result": 0},
}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower().lstrip("@")
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _body(capability: str, p: dict) -> dict:
    if capability == "contact.find":
        name = " ".join(x for x in (str(p["first_name"]).strip(), str(p["last_name"]).strip()) if x)
        return {"name": name, "domain": _clean_domain(p["company_domain"])}
    if capability == "contact.verify":
        return {"email": str(p["email"]).strip().lower()}
    return {"linkedin_url": str(p["profile_url"]).strip()}


def _contact(body: dict) -> dict:
    c = body.get("contact")
    return c if isinstance(c, dict) else {}


def _error_detail(body: dict) -> str:
    return str(body.get("error") or body.get("message") or "")[:200]


class FindymailAdapter:
    provider_slug = "findymail"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"findymail does not serve {capability}.")
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability == "contact.verify" and "@" not in str(payload.get("email", "")):
            raise err("invalid_request", "email must contain an @.")
        if capability == "contact.phone" and "linkedin.com/" not in str(payload.get("profile_url") or "").lower():
            raise err("provider_not_available", "findymail finds a phone from a LinkedIn profile_url; none given.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING.get(capability)
        return Quote(price_micro=pricing["base"] if pricing else self.price_micro)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        headers = {"Authorization": f"Bearer {get_settings().findymail_api_key}", "Accept": "application/json",
                   "Content-Type": "application/json"}
        try:
            r = httpx.post(f"{API_BASE}{ENDPOINTS[capability][0]}", json=_body(capability, payload),
                           headers=headers, timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "findymail timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = _error_detail(body)
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no result")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="findymail timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="findymail rate limit reached")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="findymail account is out of credits")
        if code == 423:
            return Outcome("provider_error", billable=False, detail="findymail subscription is paused")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="findymail rejected the platform credentials")
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"findymail HTTP {code}: {detail}")
        if capability == "contact.find":
            return Outcome("succeeded", billable=True) if "@" in str(_contact(body).get("email") or "") else no_match
        if capability == "contact.verify":
            return Outcome("succeeded", billable=True) if body.get("verified") is True else no_match
        if capability == "contact.phone":
            return Outcome("succeeded", billable=True) if body.get("phone") else no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code >= 400:
            return 0, "estimated"
        body = response.payload
        if capability == "contact.find":
            return (round(CREDIT_USD * 1_000_000) if "@" in str(_contact(body).get("email") or "") else 0), "estimated"
        if capability == "contact.verify":
            return round(VERIFY_USD * 1_000_000), "estimated"
        return (round(PHONE_CREDITS * CREDIT_USD * 1_000_000) if body.get("phone") else 0), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        body = response.payload
        if capability == "contact.find":
            c = _contact(body)
            first, _, last = str(c.get("name") or "").partition(" ")
            return {"email": str(c.get("email") or "").lower(), "status": "valid", "provider_status": "verified",
                    "person": {"first_name": first, "last_name": last, "position": ""},
                    "company": {"name": "", "domain": c.get("domain") or ""}}
        if capability == "contact.verify":
            ok = body.get("verified") is True
            return {"email": body.get("email") or "", "status": "valid" if ok else "unknown",
                    "provider_status": "verified" if ok else "not_verified", "mail_provider": body.get("provider") or ""}
        return {"phone": body.get("phone") or "", "type": str(body.get("line_type") or "").lower() or "mobile"}
