"""Live Exa adapter (2026-09-01): neural web search with page text, built for
agents that need sources they can quote.

  web.search → POST https://api.exa.ai/search  (type auto, text contents)"""

import time

import httpx

from .. import search_filters
from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_URL = "https://api.exa.ai/search"
TIMEOUT_S = 60
DEFAULT_LIMIT = 10
MAX_LIMIT = 25
TEXT_CHARS = 1500

ENDPOINTS: dict[str, list[str]] = {"web.search": ["/search"]}
VERIFIED: set[str] = set()
SEARCH_USD = 0.0
CONTENTS_USD = 0.0
PRICING: dict[str, dict[str, int]] = {"web.search": {"base": price(SEARCH_USD), "per_result": per_result(CONTENTS_USD)}}


def _limit(p: dict) -> int:
    return max(1, min(int(p.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))


def _body(p: dict) -> dict:
    body = {"query": str(p["query"]).strip(), "type": "auto", "numResults": _limit(p),
            "contents": {"text": {"maxCharacters": TEXT_CHARS}}}
    f = search_filters.parse("web.search", p)
    if f:
        body["query"] = f.query or " ".join(f.domains)
        if f.domains:
            body["includeDomains"] = f.domains
        if f.start:
            body["startPublishedDate"] = f"{f.start.isoformat()}T00:00:00.000Z"
        if f.end:
            body["endPublishedDate"] = f"{f.end.isoformat()}T23:59:59.999Z"
    return body


class ExaAdapter:
    provider_slug = "exa"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"exa does not serve {capability}.")
        if not str(payload.get("query") or "").strip():
            raise err("invalid_request", "query is required.")
        limit = payload.get("limit")
        if limit is not None and (not str(limit).isdigit() or int(limit) < 1):
            raise err("invalid_request", "limit must be a positive integer.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING["web.search"]
        return Quote(price_micro=pricing["base"] + pricing["per_result"] * _limit(payload))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            r = httpx.post(API_URL, json=_body(payload),
                           headers={"x-api-key": get_settings().exa_api_key, "Content-Type": "application/json"},
                           timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "exa timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = str(body.get("error") or body.get("message") or body.get("tag") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="exa timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="exa rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="exa rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="exa platform account is out of credits")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"exa HTTP {code}: {detail}")
        results = body.get("results")
        if isinstance(results, list) and results:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail="exa returned no results")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        cost = (response.payload.get("costDollars") or {}).get("total") if isinstance(response.payload, dict) else None
        if cost is not None:
            return round(float(cost) * 1_000_000), "measured"
        return (0, "estimated") if response.status_code >= 400 else (None, None)

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        results = []
        for i, it in enumerate(response.payload.get("results") or []):
            if not isinstance(it, dict):
                continue
            text = str(it.get("text") or "")
            results.append({
                "position": i + 1,
                "title": it.get("title") or "",
                "url": it.get("url") or "",
                "snippet": text[:400],
                "text": text,
                "published_at": it.get("publishedDate") or "",
                "author": it.get("author") or "",
                "score": it.get("score"),
            })
        return {"query": "", "results": results, "provider_items": len(results)}
