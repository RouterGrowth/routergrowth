"""Live MillionVerifier adapter (2026-09-01): bulk-grade email verification
at the lowest credible per-check price.

  contact.verify → GET https://api.millionverifier.com/api/v3/?api&email&timeout"""

import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_URL = "https://api.millionverifier.com/api/v3/"
TIMEOUT_S = 45
CREDIT_USD = 0.0

ENDPOINTS: dict[str, list[str]] = {"contact.verify": ["/api/v3/"]}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {"contact.verify": {"base": price(CREDIT_USD), "per_result": 0}}

_STATUS = {"ok": "valid", "invalid": "invalid", "catch_all": "catch_all", "disposable": "invalid"}


class MillionVerifierAdapter:
    provider_slug = "millionverifier"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"millionverifier does not serve {capability}.")
        if not payload.get("email") or "@" not in str(payload["email"]):
            raise err("invalid_request", "email is required and must contain an @.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING["contact.verify"]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            r = httpx.get(API_URL, params={"api": get_settings().millionverifier_api_key,
                                           "email": str(payload["email"]).strip().lower(), "timeout": 20},
                          timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "millionverifier timed out"},
                                       int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="millionverifier timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="millionverifier rate limit")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"millionverifier HTTP {code}")
        error = str(body.get("error") or "").strip()
        if error:
            low = error.lower()
            if "api" in low and "key" in low:
                return Outcome("provider_error", billable=False, detail="millionverifier rejected the platform credentials")
            if "credit" in low:
                return Outcome("provider_error", billable=False, detail="millionverifier platform account is out of credits")
            return Outcome("provider_error", billable=False, detail=f"millionverifier: {error[:160]}")
        result = str(body.get("result") or "").lower()
        if result in _STATUS:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                       detail=f"millionverifier result {result or 'empty'}: {body.get('subresult') or ''}"[:200])

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code >= 400 or response.payload.get("error"):
            return 0, "estimated"
        result = str(response.payload.get("result") or "").lower()
        return (round(CREDIT_USD * 1_000_000) if result in _STATUS else 0), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        result = str(b.get("result") or "").lower()
        return {
            "email": b.get("email") or "",
            "status": _STATUS.get(result, result),
            "provider_status": result,
            "quality": b.get("quality") or "",
            "reason": b.get("subresult") or "",
            "catch_all": result == "catch_all",
            "disposable": result == "disposable",
            "free_mailbox": b.get("free"),
            "role_address": b.get("role"),
            "did_you_mean": b.get("didyoumean") or "",
        }
