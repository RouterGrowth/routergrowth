"""Generic adapter for raw provider endpoints (app/endpoints.py)."""

import ipaddress
import json
import math
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from ..config import get_settings
from ..endpoints import RAW_PROVIDERS, estimate_micro, example_input, field_lines
from ..errors import ApiError, err
from ..models import ProviderEndpoint
from ..pricing import PAYG_MARKUP_BPS
from . import francetravail, rb2b
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

TIMEOUT_S = 120
APIFY_WAIT_S = 90
APIFY_RUN_TIMEOUT_S = 170
APIFY_ITEMS_LIMIT = 1000
APIFY_MIN_CAP_USD = 0.0


def send(method: str, url: str, **kw) -> httpx.Response:
    return httpx.request(method, url, **kw)


def _auth(provider: str) -> dict:
    """Credential placement per provider: headers, query params or HTTP basic."""
    s = get_settings()
    if provider == "dataforseo":
        return {"auth": (s.dataforseo_login, s.dataforseo_password)}
    if provider == "apify":
        return {"params": {"token": s.apify_api_token}}
    if provider == "leadmagic":
        return {"headers": {"X-API-Key": s.leadmagic_api_key}}
    if provider == "tomba":
        return {"headers": {"X-Tomba-Key": s.tomba_api_key, "X-Tomba-Secret": s.tomba_api_secret}}
    if provider == "hunter":
        return {"params": {"api_key": s.hunter_api_key}}
    if provider == "millionverifier":
        return {"params": {"api": s.millionverifier_api_key}}
    if provider == "exa":
        return {"headers": {"x-api-key": s.exa_api_key}}
    if provider == "firecrawl":
        return {"headers": {"Authorization": f"Bearer {s.firecrawl_api_key}"}}
    if provider == "findymail":
        return {"headers": {"Authorization": f"Bearer {s.findymail_api_key}"}}
    if provider == "predictleads":
        return {"headers": {"X-Api-Key": s.predictleads_api_key, "X-Api-Token": s.predictleads_api_token}}
    if provider == "scrapecreators":
        return {"headers": {"x-api-key": s.scrapecreators_api_key}}
    if provider == "tikhub":
        return {"headers": {"Authorization": f"Bearer {s.tikhub_api_key}"}}
    if provider in ("usaspending", "grantsgov", "federalregister", "rechercheentreprises", "bodacc", "decp", "boamp"):
        return {}
    if provider == "francetravail":
        return {"headers": {"Authorization": f"Bearer {francetravail.access_token()}"}}
    if provider == "apollo":
        return {"headers": {"x-api-key": s.apollo_api_key, "Cache-Control": "no-cache"}}
    if provider == "usajobs":
        return {"headers": {"Authorization-Key": s.usajobs_api_key, "User-Agent": s.usajobs_user_agent,
                            "Host": "data.usajobs.gov"}}
    if provider == "rb2b":
        return {"headers": {"Api-Key": s.rb2b_api_key}}
    raise err("provider_not_available", f"'{provider}' has no raw endpoint profile.")


_NOTE_KEYS = frozenset({"message", "error", "status", "success", "detail", "credits_consumed"})


def _blank(value) -> bool:
    """No data in an answer: empty values and zeros, or only a note about the miss."""
    if isinstance(value, dict):
        return all(_blank(v) for k, v in value.items() if k not in _NOTE_KEYS)
    if isinstance(value, list):
        return all(_blank(v) for v in value)
    return value is None or value == "" or value is False or value == 0


def _miss_or_unknown(p: dict) -> int | None:
    return 0 if _blank(p) else None


def _found_rows(p: dict) -> int | None:
    """Records in a list answer (a top-level list arrives as raw)."""
    rows = p.get("raw") if isinstance(p.get("raw"), list) else None
    if rows is None:
        return _miss_or_unknown(p)
    return sum(1 for r in rows if not _blank(r))


def _verified_email(p: dict) -> int:
    contact = p.get("contact") if isinstance(p.get("contact"), dict) else {}
    return int("@" in str(contact.get("email") or ""))


def _apollo_people(p: dict) -> int:
    from .apollo import _matched
    if "matches" in p:
        return sum(1 for m in p.get("matches") or [] if isinstance(m, dict) and _matched(m))
    return int(isinstance(p.get("person"), dict) and _matched(p["person"]))


def _apollo_orgs(p: dict) -> int | None:
    if "organizations" in p:
        return sum(1 for o in p.get("organizations") or [] if isinstance(o, dict) and (o.get("id") or o.get("name")))
    return int(bool(p.get("organization"))) if "organization" in p else _miss_or_unknown(p)


HIT_BILLED: dict[tuple[str, str], tuple] = {
    **{("leadmagic", path): (_miss_or_unknown, 1) for path in (
        "/people/email-finder", "/people/mobile-finder", "/companies/company-search",
        "/companies/company-funding", "/jobs/jobs-finder")},
    ("findymail", "/api/search/name"): (_verified_email, 1),
    ("findymail", "/api/search/business-profile"): (_verified_email, 1),
    ("findymail", "/api/search/phone"): (lambda p: int(bool(p.get("phone"))), 1),
    ("findymail", "/api/search/employees"): (_found_rows, 5),
    ("findymail", "/api/search/company"): (_miss_or_unknown, 1),
    ("apollo", "/people/match"): (_apollo_people, 1),
    ("apollo", "/people/bulk_match"): (_apollo_people, 10),
    ("apollo", "/organizations/enrich"): (_apollo_orgs, 1),
    ("apollo", "/organizations/bulk_enrich"): (_apollo_orgs, 10),
}


def _credit_usd(provider: str) -> float | None:
    """The platform's price of one credit at a provider that reports credits_consumed."""
    if provider == "leadmagic":
        from .leadmagic import CREDIT_USD
        return CREDIT_USD
    if provider == "apollo":
        from .apollo import CREDIT_USD
        return CREDIT_USD
    return None


def hit_cost_micro(row: ProviderEndpoint, body, payload: dict) -> int | None:
    """What a 200 answer from a provider that bills only what it finds spent,
    or None when the rate card stands."""
    credits, credit_usd = payload.get("credits_consumed"), _credit_usd(row.provider)
    if credit_usd and isinstance(credits, (int, float)) and not isinstance(credits, bool):
        return round(float(credits) * credit_usd * 1_000_000)
    rule = HIT_BILLED.get((row.provider, row.endpoint))
    units = rule[0](payload) if rule else None
    if units is None:
        return None
    est = estimate_micro(row, body)
    return None if est is None else round(est * units / rule[1])


def without_cost(provider: str, payload):
    """The provider's payload minus what the call cost it (DataForSEO's cost at
    the root and on each task, Apify's usageTotalUsd): beside the charge it
    shows the markup. Settlement reads the response, never this copy."""
    if not isinstance(payload, dict):
        return payload
    if provider == "dataforseo":
        out = {k: v for k, v in payload.items() if k != "cost"}
        if isinstance(out.get("tasks"), list):
            out["tasks"] = [{k: v for k, v in t.items() if k != "cost"} if isinstance(t, dict) else t
                            for t in out["tasks"]]
        return out
    if provider == "apify" and isinstance(payload.get("run"), dict):
        return {**payload, "run": {k: v for k, v in payload["run"].items() if k != "usageTotalUsd"}}
    return payload


def _fill_path(template: str, params: dict) -> str:
    """Substitute {placeholders} with percent-encoded values.

    A value is one path segment and nothing else: it is quoted with no safe
    characters, and anything that would change the route (a slash, a query or
    fragment marker, dot-segments) is refused. httpx collapses ".." in URLs,
    so an unencoded value could otherwise walk the platform credential to any
    endpoint on the provider's API.
    """
    out = template
    for k, v in (params or {}).items():
        value = str(v)
        if not value or value in (".", "..") or any(ch in value for ch in "/?#\\") or "\x00" in value:
            raise err("invalid_request",
                      f"Path parameter '{k}' must be a single path segment (no '/', '?', '#' or '..').")
        out = out.replace("{" + str(k) + "}", quote(value, safe=""))
    if "{" in out and "}" in out:
        missing = out[out.index("{") + 1:out.index("}")]
        raise err("invalid_request", f"Path parameter '{missing}' is required for {template}.")
    return out


class EndpointAdapter:
    """ProviderAdapter-shaped, keyed on a registry row instead of a capability."""

    def __init__(self, row: ProviderEndpoint, hold_micro: int):
        self.row = row
        self.provider_slug = row.provider
        self.hold_micro = hold_micro
        self.profile = RAW_PROVIDERS[row.provider]

    def validate_input(self, payload: dict) -> dict:
        body, query, path = payload.get("body"), payload.get("query") or {}, payload.get("path") or {}
        if not isinstance(query, dict) or not isinstance(path, dict):
            raise err("invalid_request", "'query' and 'path' must be objects.")
        if self.profile["body"] == "task":
            if isinstance(body, dict):
                body = [body]
            if not isinstance(body, list) or not body or not all(isinstance(t, dict) for t in body):
                raise err("invalid_request", "DataForSEO input is one task object, or an array of task objects.")
            if len(body) > get_settings().raw_max_tasks:
                raise err("invalid_request", f"At most {get_settings().raw_max_tasks} tasks per raw call.")
        elif body is not None and not isinstance(body, dict):
            raise err("invalid_request", "'input' must be a JSON object.")
        if self.row.provider == "apollo" and isinstance(body, dict) and body.get("reveal_phone_number"):
            raise err("invalid_request", "reveal_phone_number is not offered on raw Apollo calls; "
                                         "run the contact.phone capability for a mobile number.")
        spec = self.row.input or {}
        required = ((spec.get("body") or {}).get("required") or []) if isinstance(spec.get("body"), dict) else []
        if required:
            for item in (body if isinstance(body, list) else [body]):
                missing = [k for k in required if not isinstance(item, dict) or k not in item]
                if missing:
                    lines = field_lines(self.row, missing)
                    example = example_input(self.row)
                    raise err("invalid_request",
                              f"Missing required input field(s): {', '.join(missing)}. "
                              + (" ".join(f"{ln}." for ln in lines) + " " if lines else "")
                              + (f"Example input: {json.dumps(example)}" if example else ""),
                              {"required": required, "fields": lines, "example": example})
        props = ((spec.get("body") or {}).get("properties") or {}) if isinstance(spec.get("body"), dict) else {}
        for name, prop in props.items():
            if not (isinstance(prop, dict) and prop.get("format") == "ip"):
                continue
            for item in (body if isinstance(body, list) else [body]):
                value = item.get(name) if isinstance(item, dict) else None
                if value is None:
                    continue
                try:
                    ipaddress.ip_address(str(value).strip())
                except ValueError:
                    raise err("invalid_request",
                              f"{name} must be an IPv4 or IPv6 address, e.g. 203.0.113.42; got {str(value)[:60]!r}.",
                              {"field": name}) from None
        return {"body": body if body is not None else {}, "query": query, "path": path}

    def quote(self, payload: dict) -> Quote:
        return Quote(price_micro=estimate_micro(self.row, payload.get("body")) or self.hold_micro)

    def execute(self, payload: dict, credential: Secret | None = None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if self.row.provider == "apify":
                status, body = self._apify(payload)
            else:
                status, body = self._http(payload)
        except httpx.TimeoutException:
            return RawProviderResponse(status_code=408, payload={"error": f"{self.row.provider} timed out"},
                                       duration_ms=int((time.monotonic() - started) * 1000))
        except httpx.HTTPError as e:
            return RawProviderResponse(status_code=502, payload={"error": f"{self.row.provider} unreachable: {e.__class__.__name__}"},
                                       duration_ms=int((time.monotonic() - started) * 1000))
        except ApiError as e:
            if self.row.provider != "francetravail":
                raise
            return RawProviderResponse(status_code=502, payload={"error": e.message},
                                       duration_ms=int((time.monotonic() - started) * 1000))
        return RawProviderResponse(status_code=status, payload=body,
                                   duration_ms=int((time.monotonic() - started) * 1000))

    def classify(self, response: RawProviderResponse) -> Outcome:
        p = response.payload if isinstance(response.payload, dict) else {}
        if response.status_code == 408:
            return Outcome("provider_timeout", billable=False, detail=f"{self.row.provider} timed out")
        if response.status_code == 429:
            return Outcome("provider_rate_limited", billable=False, detail=f"{self.row.provider} rate limit")
        if self.row.provider == "rb2b" and response.status_code in (401, 402, 404):
            if response.status_code == 404:
                return Outcome("no_match", billable=rb2b.MISS_BILLED, detail="rb2b found no record for this input")
            if response.status_code == 402:
                return Outcome("provider_error", billable=False, detail="rb2b account is out of credits")
            return Outcome("provider_error", billable=False, detail="rb2b rejected the platform credentials")
        if response.status_code >= 400:
            detail = str(p.get("error") or p.get("message") or p.get("status_message") or "")[:400]
            return Outcome("provider_error", billable=False, detail=detail or f"{self.row.provider} HTTP {response.status_code}")
        if self.row.provider == "dataforseo":
            tasks = p.get("tasks") or []
            if tasks and all(int(t.get("status_code", 0) or 0) >= 40000 for t in tasks if isinstance(t, dict)):
                msg = next((t.get("status_message") for t in tasks if isinstance(t, dict)), "")
                return Outcome("provider_error", billable=False, detail=f"dataforseo: {msg}"[:400])
        if self.row.provider == "apify":
            run = p.get("run") or {}
            if run.get("status") not in (None, "SUCCEEDED"):
                status = str(run.get("status") or "FAILED").lower()
                message = str(run.get("statusMessage") or "").strip()
                detail = f"apify run {status}" + (f": {message}" if message else "")
                if status == "aborted" and (not message or "charge" in message.lower() or "limit" in message.lower()):
                    detail += " (the actor hit its charge cap; raise max_cost)"
                items = p.get("items")
                if items:
                    return Outcome("succeeded", billable=True,
                                   detail=f"partial: {detail}; {len(items)} items returned"[:400])
                return Outcome("provider_error", billable=False, detail=detail[:400])
        return Outcome("succeeded", billable=True)

    def cost(self, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        p = response.payload if isinstance(response.payload, dict) else {}
        if self.row.provider == "rb2b" and response.status_code == 404 and not rb2b.MISS_BILLED:
            return 0, "measured"
        if self.row.provider == "rb2b" and response.status_code in (401, 402):
            return 0, "measured"
        if self.row.provider == "dataforseo":
            total, seen = 0.0, False
            for t in p.get("tasks") or []:
                if isinstance(t, dict) and t.get("cost") is not None:
                    total += float(t["cost"])
                    seen = True
            return (round(total * 1_000_000), "measured") if seen else (None, None)
        if self.row.provider == "apify":
            cost = self.row.cost or {}
            run = p.get("run") or {}
            usage = run.get("usageTotalUsd")
            per, items = cost.get("per_result_micro"), p.get("items")
            reported = round(float(usage) * 1_000_000) if usage is not None else None
            card = int(per) * len(items) if per and isinstance(items, list) else None
            if run.get("id") and (reported is not None or card is not None):
                return max(v for v in (reported, card) if v is not None), "provisional"
            unreported = not usage and cost.get("model") == "per_event" and bool(items)
            if usage is not None and not unreported:
                return round(float(usage) * 1_000_000), "measured"
            if per and isinstance(items, list):
                return int(per) * len(items), "estimated"
            return (0, "measured") if usage is not None else (None, None)
        if response.status_code < 400:
            spent = hit_cost_micro(self.row, payload.get("body"), p)
            if spent is not None:
                return spent, "estimated"
        est = estimate_micro(self.row, payload.get("body"))
        return (est, "estimated") if est is not None else (None, None)

    def normalize(self, response: RawProviderResponse) -> dict:
        return {"provider": self.row.provider, "endpoint": self.row.endpoint,
                "http_status": response.status_code, "raw": True,
                "data": without_cost(self.row.provider, response.payload)}

    def _http(self, payload: dict) -> tuple[int, dict]:
        auth = _auth(self.row.provider)
        url = self.profile["base"] + _fill_path(self.row.endpoint, payload.get("path"))
        params = {**(payload.get("query") or {}), **(auth.get("params") or {})}
        headers = {"Accept": "application/json", **(auth.get("headers") or {})}
        body = payload.get("body")
        method = (self.row.method or "POST").upper()
        kw = {"params": params, "headers": headers, "timeout": TIMEOUT_S}
        if auth.get("auth"):
            kw["auth"] = auth["auth"]
        if method == "GET":
            if isinstance(body, dict) and body:
                kw["params"] = {**body, **params}
        else:
            kw["json"] = body
        r = send(method, url, **kw)
        return r.status_code, parse_json(r)

    def _apify(self, payload: dict) -> tuple[int, dict]:
        """Start the actor with a hard charge cap, wait, then read its dataset."""
        s = get_settings()
        base = self.profile["base"]
        actor = self.row.endpoint.strip("/").replace("/", "~", 1)
        params = {"token": s.apify_api_token, "waitForFinish": APIFY_WAIT_S, "timeout": APIFY_RUN_TIMEOUT_S}
        if (self.row.cost or {}).get("model") == "per_event":
            markup = s.cost_plus_markup_bps / 10_000
            cap_usd = self.hold_micro / markup / 1_000_000
            if cap_usd < APIFY_MIN_CAP_USD:
                need = math.ceil(round(APIFY_MIN_CAP_USD * max(markup, PAYG_MARKUP_BPS / 10_000), 6) * 100) / 100
                return 400, {"error": f"max_cost ${self.hold_micro / 1_000_000:.2f} lets the actor spend ${cap_usd:.4f}, "
                                      f"below Apify's ${APIFY_MIN_CAP_USD:.2f} minimum charge cap per run. "
                                      f"Set max_cost to at least ${need:.2f} for this endpoint."}
            params["maxTotalChargeUsd"] = f"{cap_usd:.4f}"
        r = send("POST", f"{base}/acts/{actor}/runs", params=params, json=payload.get("body") or {},
                 headers={"Content-Type": "application/json"}, timeout=APIFY_WAIT_S + 30)
        body = parse_json(r)
        if r.status_code >= 400:
            return r.status_code, {"error": (body.get("error") or {}).get("message") or body.get("raw") or f"apify HTTP {r.status_code}"}
        run = body.get("data") or {}
        deadline = time.monotonic() + APIFY_RUN_TIMEOUT_S
        while run.get("status") in ("READY", "RUNNING") and time.monotonic() < deadline:
            time.sleep(2)
            rr = send("GET", f"{base}/actor-runs/{run['id']}", params={"token": s.apify_api_token}, timeout=30)
            run = (parse_json(rr).get("data") or run)
        items: list = []
        if run.get("defaultDatasetId"):
            ri = send("GET", f"{base}/datasets/{run['defaultDatasetId']}/items",
                      params={"token": s.apify_api_token, "format": "json", "clean": "true", "limit": APIFY_ITEMS_LIMIT},
                      timeout=60)
            data = parse_json(ri)
            items = data if isinstance(data, list) else data.get("raw") if isinstance(data.get("raw"), list) else []
        keep = {k: run.get(k) for k in ("id", "status", "startedAt", "finishedAt", "usageTotalUsd",
                                        "defaultDatasetId", "statusMessage", "exitCode")}
        keep["fetched_at"] = datetime.now(timezone.utc).isoformat()
        return 200, {"run": keep, "items": items}
