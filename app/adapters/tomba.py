"""Live Tomba adapter (2026-09-01): the cheapest verified email finder on the
market, the contact.find waterfall opener.

  contact.find    → GET /v1/email-finder?domain&first_name&last_name
                    "If we can't find a valid email, your search is free"
  contact.verify  → GET /v1/email-verifier?email
                    verification credits come bundled with finder credits"""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.tomba.io/v1"
TIMEOUT_S = 45
CREDIT_USD = 0.0

ENDPOINTS: dict[str, list[str]] = {
    "contact.find": ["/email-finder"],
    "contact.verify": ["/email-verifier"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {
    "contact.find":   {"base": price(CREDIT_USD), "per_result": 0},
    "contact.verify": {"base": price(0.0), "per_result": 0},
}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _params(capability: str, p: dict) -> dict:
    if capability == "contact.find":
        return {"domain": _clean_domain(p["company_domain"]),
                "first_name": str(p["first_name"]).strip(), "last_name": str(p["last_name"]).strip()}
    return {"email": str(p["email"]).strip().lower()}


class TombaAdapter:
    provider_slug = "tomba"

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
            raise err("provider_not_available", f"tomba does not serve {capability}.")
        if capability == "contact.verify" and "@" not in str(payload["email"]):
            raise err("invalid_request", "email must contain an @.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING.get(capability)
        return Quote(price_micro=pricing["base"] if pricing else self.price_micro)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        s = get_settings()
        started = time.monotonic()
        try:
            r = httpx.get(f"{API_BASE}{ENDPOINTS[capability][0]}", params=_params(capability, payload),
                          headers={"X-Tomba-Key": s.tomba_api_key, "X-Tomba-Secret": s.tomba_api_secret},
                          timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "tomba timed out"},
                                       int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        message = str((body.get("errors") or body.get("error") or body.get("message") or ""))[:200]
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=message or "no result")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="tomba timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="tomba rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="tomba rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="tomba platform account is out of credits")
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"tomba HTTP {code}: {message}")
        data = body.get("data") or {}
        if capability == "contact.find":
            email = data.get("email")
            status = ((data.get("verification") or {}).get("status") or "").lower()
            if email and status != "invalid":
                return Outcome("succeeded", billable=True)
            return no_match
        if capability == "contact.verify":
            info = data.get("email") if isinstance(data.get("email"), dict) else {}
            if (info.get("status") or "").lower() in ("valid", "invalid"):
                return Outcome("succeeded", billable=True)
            return no_match
        return Outcome("provider_error", billable=False, detail="unsupported capability")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code >= 400:
            return 0, "estimated"
        if capability == "contact.find":
            found = bool((response.payload.get("data") or {}).get("email"))
            return (round(CREDIT_USD * 1_000_000) if found else 0), "estimated"
        return 0, "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        data = response.payload.get("data") or {}
        if capability == "contact.find":
            ver = data.get("verification") or {}
            return {
                "email": data.get("email") or "",
                "status": ver.get("status") or "",
                "score": data.get("score"),
                "verified_at": ver.get("date") or "",
                "person": {"first_name": data.get("first_name") or "", "last_name": data.get("last_name") or "",
                           "position": data.get("position") or ""},
                "company": {"name": data.get("company") or "", "domain": data.get("domain") or ""},
                "sources": [s.get("uri") for s in (data.get("sources") or []) if isinstance(s, dict) and s.get("uri")][:10],
            }
        info = data.get("email") if isinstance(data.get("email"), dict) else {}
        return {
            "email": info.get("email") or "",
            "status": info.get("status") or "",
            "result": info.get("result") or "",
            "score": info.get("score"),
            "catch_all": info.get("accept_all"),
            "disposable": info.get("disposable"),
            "webmail": info.get("webmail"),
            "mx_provider": info.get("smtp_provider") or "",
            "smtp_check": info.get("smtp_check"),
        }
