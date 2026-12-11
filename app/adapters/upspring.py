"""Upspring on Firecrawl's Alexandria (2026-12-03): ad intelligence across Meta, TikTok, YouTube,
Google, LinkedIn, Reddit and AppLovin, every ad tagged by hook, funnel, persona, offer and claim.

  ads.advertiser          → advertisers/by-domain {domain, country}        50 credits an available advertiser
  ads.creatives           → ads/search {q, filters, limit, cursor}         25 credits a non-empty page
  ads.breakdown           → ads/breakdown {group_by, filters}              25 credits a non-empty breakdown
  ads.landing_pages       → ads/landing-pages {q, filters, sort, cursor}   25 credits a non-empty page
  ads.similar_advertisers → advertisers/similar {id, match_on, country}    25 credits a non-empty result"""

import time

import httpx

from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json
from .firecrawl import API_BASE as FIRECRAWL_BASE
from .firecrawl import CREDIT_USD

TIMEOUT_S = 60

ROUTES: dict[str, tuple[str, int]] = {
    "ads.advertiser": ("advertisers/by-domain", 50),
    "ads.creatives": ("ads/search", 25),
    "ads.breakdown": ("ads/breakdown", 25),
    "ads.landing_pages": ("ads/landing-pages", 25),
    "ads.similar_advertisers": ("advertisers/similar", 25),
}
ENDPOINTS: dict[str, list[str]] = {cap: [f"alexandria:upspring/{route}"] for cap, (route, _) in ROUTES.items()}
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(credits * CREDIT_USD), "per_result": 0}
                                      for cap, (_, credits) in ROUTES.items()}
VERIFIED: set[str] = set()

GROUP_BY = ("media_type", "hook_archetype", "hook_polarity", "funnel", "persona", "archetype", "mechanism",
            "positioning", "offer_type", "persuasion_technique", "claim_type", "evidence_type")
DIMENSIONS = GROUP_BY
MATCH_ON = ("competitors", "same_profile")
LP_SORT = ("rank", "share", "recent")
LIMITS = {"ads.creatives": 100, "ads.landing_pages": 50, "ads.similar_advertisers": 25}


def _clean_domain(value) -> str:
    d = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0].split("?")[0]


def _csv(value) -> str:
    if isinstance(value, (list, tuple)):
        return ",".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def _list(value) -> list[str]:
    if isinstance(value, str):
        value = value.split(",")
    return [str(v).strip() for v in value or [] if str(v).strip()]


def _bool(value) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return "true" if value.strip().lower() in ("true", "1", "yes") else "false"
    return "true" if value else "false"


def _limit(capability: str, payload: dict) -> int | None:
    if payload.get("limit") in (None, ""):
        return None
    try:
        n = int(payload["limit"])
    except (TypeError, ValueError):
        raise err("invalid_request", "limit must be a whole number.")
    return max(1, min(n, LIMITS[capability]))


def _filters(payload: dict) -> dict:
    """The ad filters shared by ads/search and ads/breakdown."""
    out: dict = {}
    if payload.get("vertical"):
        out["vertical"] = _list(payload["vertical"])
    if payload.get("category"):
        out["category"] = str(payload["category"])
    if payload.get("advertiser_id"):
        out["advertiser_id"] = _list(payload["advertiser_id"])
    if payload.get("countries"):
        out["countries"] = _csv(payload["countries"]).upper()
    if _bool(payload.get("is_active")) is not None:
        out["is_active"] = _bool(payload.get("is_active"))
    if payload.get("recency_days") not in (None, ""):
        out["recency_days"] = max(1, min(int(payload["recency_days"]), 365))
    for dim in DIMENSIONS:
        if payload.get(dim):
            out[dim] = _list(payload[dim])
    return out


def options(capability: str, payload: dict) -> dict:
    """The Alexandria options for one call."""
    if capability == "ads.advertiser":
        out = {"domain": _clean_domain(payload.get("domain")), "sync": "true"}
        if payload.get("country"):
            out["country"] = str(payload["country"]).strip().upper()
        return out
    if capability == "ads.creatives":
        out = {"q": str(payload.get("query") or "").strip(), **_filters(payload)}
        if _bool(payload.get("include_media")) == "true":
            out["include"] = "media"
    elif capability == "ads.breakdown":
        out = {"group_by": payload.get("group_by"), **_filters(payload)}
    elif capability == "ads.landing_pages":
        out = {}
        if payload.get("query"):
            out["q"] = str(payload["query"]).strip()[:100]
        if payload.get("advertiser_id"):
            out["advertiser_id"] = _csv(payload["advertiser_id"])
        for key in ("vertical", "category", "page_type"):
            if payload.get(key):
                out[key] = str(payload[key])
        if payload.get("countries"):
            out["countries"] = _csv(payload["countries"]).upper()
        if payload.get("sort"):
            out["sort"] = payload["sort"]
        if _bool(payload.get("active_only")) == "false":
            out["active"] = "all"
    else:
        out = {"id": str(payload.get("advertiser_id") or "").strip()}
        if payload.get("match_on"):
            out["match_on"] = payload["match_on"]
        if payload.get("country"):
            out["country"] = str(payload["country"]).strip().upper()
    limit = _limit(capability, payload) if capability in LIMITS else None
    if limit:
        out["limit"] = limit
    if payload.get("cursor") and capability in ("ads.creatives", "ads.landing_pages"):
        out["cursor"] = str(payload["cursor"])
    return out


def _item(got: dict) -> dict:
    data = got.get("data")
    if isinstance(data, dict) and isinstance(data.get("alexandria"), list):
        items = [i for i in data["alexandria"] if isinstance(i, dict)]
        return next((i for i in items if i.get("provider") == "upspring"), items[0] if items else {})
    return got


def _rows(response: RawProviderResponse) -> list:
    data = (response.payload or {}).get("data")
    return data if isinstance(data, list) else []


class UpspringAdapter:
    provider_slug = "upspring"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ROUTES)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ROUTES:
            raise err("provider_not_available", f"upspring does not serve {capability}.")
        if capability == "ads.advertiser" and "." not in _clean_domain(payload.get("domain")):
            raise err("invalid_request", "domain must be an advertiser's website, e.g. allbirds.com.")
        if capability == "ads.creatives" and not str(payload.get("query") or "").strip():
            raise err("invalid_request", "query is required: a brief such as 'UGC skincare ads with a before-and-after hook'.")
        if capability == "ads.breakdown" and payload.get("group_by") not in GROUP_BY:
            raise err("invalid_request", f"group_by must be one of {', '.join(GROUP_BY)}.")
        if capability == "ads.similar_advertisers":
            if not str(payload.get("advertiser_id") or "").strip():
                raise err("invalid_request", "advertiser_id is required: the id ads.advertiser returns (the brand's Facebook page id).")
            if payload.get("match_on") and payload["match_on"] not in MATCH_ON:
                raise err("invalid_request", f"match_on must be one of {', '.join(MATCH_ON)}.")
        if capability == "ads.landing_pages" and payload.get("sort") and payload["sort"] not in LP_SORT:
            raise err("invalid_request", f"sort must be one of {', '.join(LP_SORT)}.")
        try:
            options(capability, payload)
        except (TypeError, ValueError):
            raise err("invalid_request", "recency_days must be a whole number of days.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        took = lambda: int((time.monotonic() - started) * 1000)
        body = {"alexandria": {"provider": "upspring", "capability": ROUTES[capability][0], "options": options(capability, payload)}}
        headers = {"Authorization": f"Bearer {get_settings().firecrawl_api_key}", "Content-Type": "application/json"}
        try:
            r = httpx.post(f"{FIRECRAWL_BASE}/scrape", json=body, headers=headers, timeout=TIMEOUT_S)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "upspring timed out"}, took())
        except httpx.HTTPError as e:
            return RawProviderResponse(502, {"error": f"firecrawl unreachable: {e.__class__.__name__}"}, took())
        got = parse_json(r)
        if r.status_code >= 400 or got.get("success") is False:
            return RawProviderResponse(r.status_code if r.status_code >= 400 else 502,
                                       {"error": str(got.get("error") or f"firecrawl HTTP {r.status_code}")[:300]}, took())
        item = _item(got)
        problem = item.get("error") if isinstance(item.get("error"), dict) else None
        status = int(problem.get("status") or 502) if problem else 200
        out = {"creditsCost": item.get("creditsCost"), "data": item.get("data"), "meta": item.get("meta"),
               "_group_by": payload.get("group_by") if capability == "ads.breakdown" else None}
        if isinstance(item.get("data"), dict) and isinstance(item["data"].get("data"), (list, dict)):
            out["data"], out["meta"] = item["data"].get("data"), item["data"].get("meta") or item.get("meta")
        if problem:
            out["error"] = str(problem.get("message") or problem.get("code") or "upspring error")[:300]
        return RawProviderResponse(status, out, took())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        code = response.status_code
        detail = str((response.payload or {}).get("error") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="upspring timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="upspring rate limit")
        if code in (401, 402, 403):
            return Outcome("provider_error", billable=False, detail=f"firecrawl refused the call: {detail or code}")
        if code == 404:
            return Outcome("no_match", billable=False, detail="upspring has no record for this lookup")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"upspring HTTP {code}: {detail}" if detail else f"upspring HTTP {code}")
        data = (response.payload or {}).get("data")
        if capability == "ads.advertiser":
            if not isinstance(data, dict):
                return Outcome("provider_error", billable=False, detail="upspring answered without an advertiser")
            state = data.get("status")
            if state == "pending":
                return Outcome("no_match", billable=False,
                               detail=f"upspring is still collecting this advertiser; retry after {data.get('refetch_after') or 'a few minutes'}")
            if state == "unavailable":
                return Outcome("no_match", billable=False, detail="upspring holds no ads for this advertiser")
            return Outcome("succeeded", billable=True)
        if not isinstance(data, list):
            return Outcome("provider_error", billable=False, detail="upspring answered without a list")
        if not data:
            return Outcome("no_match", billable=False, detail="upspring found nothing for these filters")
        return Outcome("succeeded", billable=True)

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        reported = (response.payload or {}).get("creditsCost")
        if isinstance(reported, (int, float)) and not isinstance(reported, bool):
            return round(reported * CREDIT_USD * 1_000_000), "measured"
        if self.classify(capability, response).billable:
            return round(ROUTES[capability][1] * CREDIT_USD * 1_000_000), "estimated"
        return 0, "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        data = (response.payload or {}).get("data")
        meta = (response.payload or {}).get("meta") if isinstance((response.payload or {}).get("meta"), dict) else {}
        if capability == "ads.advertiser":
            return {"advertiser": data if isinstance(data, dict) else {}}
        rows = _rows(response)
        if capability == "ads.creatives":
            return {"ads": rows, "count": len(rows), "next_cursor": meta.get("next_cursor"), "note": meta.get("note") or ""}
        if capability == "ads.breakdown":
            return {"group_by": (response.payload or {}).get("_group_by") or "", "groups": rows, "note": meta.get("note") or ""}
        if capability == "ads.landing_pages":
            return {"landing_pages": rows, "count": len(rows), "next_cursor": meta.get("next_cursor")}
        return {"advertisers": rows, "count": len(rows), "match_on": meta.get("match_on") or ""}
