"""funding.rounds (2026-10-16): the market-wide feed of announced funding rounds."""

import re
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import unquote

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import price
from .apify import run_actor
from .firecrawl import API_BASE as FIRECRAWL_BASE
from .firecrawl import CREDIT_USD
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

TIMEOUT_S = 45
SIGNALBASE_ACTOR = "signalbase~signalbase-funding"
SIGNALBASE_ROUND_USD = 0.0
SIGNALBASE_START_USD = 0.0
PAGE_CREDITS = 5
PAGE_MAX = 50
LIVE_WINDOW = timedelta(hours=48)

DEFAULT_DAYS, MAX_DAYS = 7, 365
DEFAULT_LIMIT, MAX_LIMIT = 25, 200
DEFAULT_LIVE_LIMIT, MAX_LIVE_LIMIT = 5, 50

STAGES = ["pre_seed", "seed", "pre_a", "series_a", "series_b", "series_c", "series_d_plus",
          "growth", "bridge", "debt", "grant", "convertible", "other"]
SIGNALBASE_ROUND = {"pre_seed": ["Pre-Seed"], "seed": ["Seed"], "series_a": ["Series A"],
                    "series_b": ["Series B"], "series_c": ["Series C"],
                    "series_d_plus": ["Series D", "Series E", "Series F", "Series G"],
                    "growth": ["Growth"], "debt": ["Debt"], "grant": ["Grant"]}

ENDPOINTS: dict[str, list[str]] = {"funding.rounds": ["alexandria:fireround/rounds/search", f"apify:{SIGNALBASE_ACTOR}"]}
VERIFIED: set[str] = {"funding.rounds"}
PRICING: dict[str, dict[str, int]] = {
    "funding.rounds": {"base": price(PAGE_CREDITS * CREDIT_USD), "per_result": 0},
}


def _pages(limit: int) -> int:
    return -(-limit // PAGE_MAX)


def _card_usd(fireround_credits: float, signalbase_ran: bool, signalbase_rows: int) -> float:
    usd = fireround_credits * CREDIT_USD
    if signalbase_ran:
        usd += SIGNALBASE_START_USD + SIGNALBASE_ROUND_USD * signalbase_rows
    return usd


def _int(payload: dict, field: str, default: int, low: int, high: int) -> int:
    v = payload.get(field, default)
    if isinstance(v, bool) or not isinstance(v, int) or not low <= v <= high:
        raise err("invalid_request", f"{field} must be a whole number from {low} to {high}.")
    return v


def _since(payload: dict, today: date) -> date:
    if payload.get("since"):
        try:
            d = date.fromisoformat(str(payload["since"])[:10])
        except ValueError:
            raise err("invalid_request", "since must be a date, YYYY-MM-DD.") from None
        if d > today:
            raise err("invalid_request", "since cannot be in the future.")
        if (today - d).days > MAX_DAYS:
            raise err("invalid_request", f"since reaches back {MAX_DAYS} days at most.")
        return d
    return today - timedelta(days=payload["days"] - 1)


def _domain(value) -> str:
    d = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    d = d.removeprefix("www.").split("/")[0].split("?")[0]
    return d if "." in d else ""


def _name_key(name: str) -> str:
    n = re.sub(r"[^a-z0-9]", "", unquote(str(name or "")).lower())
    return re.sub(r"(inc|ltd|llc|gmbh|sas|ab|bv|corp|labs|ai|hq)$", "", n) or n


def _display_name(name: str) -> str:
    """Signalbase names some companies by URL slug (souffl%c3%a9-therapeutics)."""
    raw = str(name or "").strip()
    n = unquote(raw)
    if re.fullmatch(r"[a-z0-9.%\-]+", raw) and "-" in raw:
        return " ".join(w.capitalize() for w in n.split("-") if w)
    return n


def _host(url: str) -> str:
    return _domain(url) or ""


def _stage_from_signalbase(raw) -> str:
    s = re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())
    if s in ("pre_series_a", "pre_a", "series_pre_a"):
        return "pre_a"
    if re.fullmatch(r"series_[d-z]", s):
        return "series_d_plus"
    return s if s in STAGES else "other"


def _fireround_row(r: dict) -> dict:
    c = r.get("company") or {}
    facts = r.get("company_facts") or {}
    amount = r.get("amount") or {}
    usd_m = amount.get("usd_millions")
    sources = [{"url": s.get("url"), "host": s.get("publisher") or s.get("host") or _host(s.get("url")), "title": s.get("title"),
                "published": s.get("published")} for s in r.get("sources") or [] if s.get("url")]
    primary = (r.get("primary_source") or {}).get("url")
    if primary and primary not in {s["url"] for s in sources}:
        sources.insert(0, {"url": primary, "host": _host(primary), "title": None, "published": None})
    domain = _domain(c.get("domain") or c.get("website"))
    stage = r.get("stage") if r.get("stage") in STAGES else "other"
    return {
        "id": f"{domain or _name_key(c.get('name'))}:{stage}",
        "company": {"name": c.get("name") or "", "domain": domain, "website": c.get("website") or "",
                    "linkedin_url": facts.get("linkedin_url") or "", "country": "",
                    "hq": c.get("headquarters") or c.get("hq") or "",
                    "sector": c.get("sector") or "", "description": (c.get("description") or "")[:300]},
        "stage": stage,
        "stage_as_written": r.get("stage_as_written") or "",
        "amount_usd": round(usd_m * 1_000_000) if isinstance(usd_m, (int, float)) else None,
        "amount": {"value": amount.get("value"), "currency": amount.get("currency"),
                   "as_written": amount.get("as_written")} if amount else None,
        "announced_on": r.get("announced_on"),
        "lead_investors": list(r.get("lead_investors") or []),
        "investors": list(r.get("other_investors") or []),
        "certainty": r.get("certainty") or "",
        "verified": r["verified"] if isinstance(r.get("verified"), bool)
                    else (r.get("verification") or {}).get("status") == "confirmed",
        "evidence": r.get("evidence") or ((r.get("evidence_quotes") or [None])[0]),
        "confidence": r.get("confidence"),
        "sources": sources,
        "confirmed_by": ["fireround"],
    }


def _signalbase_row(x: dict) -> dict:
    investors = [i for i in x.get("investors") or [] if isinstance(i, dict) and i.get("name")]
    domain = _domain(x.get("companyWebsite"))
    stage = _stage_from_signalbase(x.get("roundType"))
    amount = x.get("amount")
    usd = amount if isinstance(amount, (int, float)) and amount > 0 and x.get("currency") in ("USD", "$") else None
    announced = (x.get("announcedDate") or x.get("occurredAt") or "")[:10] or None
    sources = [{"url": s.get("url"), "host": _host(s.get("url")), "title": s.get("title"),
                "published": (s.get("publishedAt") or "")[:10] or None}
               for s in x.get("sources") or [] if isinstance(s, dict) and s.get("url")]
    linkedin = x.get("companyLinkedin") or ""
    if linkedin and not linkedin.startswith("http"):
        linkedin = f"https://www.{linkedin.removeprefix('www.')}"
    return {
        "id": f"{domain or _name_key(x.get('companyName'))}:{stage}",
        "company": {"name": _display_name(x.get("companyName")), "domain": domain,
                    "website": f"https://{domain}" if domain else "", "linkedin_url": linkedin,
                    "country": x.get("companyCountry") or "", "hq": "",
                    "sector": x.get("companySubcategory") or x.get("companyIndustry") or "",
                    "description": (x.get("companyDescription") or "")[:300]},
        "stage": stage,
        "stage_as_written": x.get("roundType") or "",
        "amount_usd": round(usd) if usd else None,
        "amount": {"value": amount, "currency": x.get("currency"), "as_written": None} if amount else None,
        "announced_on": announced,
        "lead_investors": [i["name"] for i in investors if i.get("isLead")],
        "investors": [i["name"] for i in investors if not i.get("isLead")],
        "certainty": "announced",
        "verified": x.get("verificationStatus") == "verified",
        "evidence": None,
        "confidence": x.get("confidenceScore"),
        "sources": sources,
        "confirmed_by": ["signalbase"],
    }


def _merge(base: dict, extra: dict) -> None:
    """Fold a Signalbase row into the Fireround row for the same company."""
    if "signalbase" not in base["confirmed_by"]:
        base["confirmed_by"].append("signalbase")
    for field in ("amount_usd", "amount", "announced_on"):
        if base[field] is None and extra[field] is not None:
            base[field] = extra[field]
    if not base["lead_investors"]:
        base["lead_investors"] = extra["lead_investors"]
    known = {n.lower() for n in base["lead_investors"] + base["investors"]}
    base["investors"] += [n for n in extra["lead_investors"] + extra["investors"] if n.lower() not in known]
    for k in ("linkedin_url", "country", "domain", "website"):
        if not base["company"][k] and extra["company"][k]:
            base["company"][k] = extra["company"][k]
    urls = {s["url"] for s in base["sources"]}
    base["sources"] += [s for s in extra["sources"] if s["url"] not in urls]
    if isinstance(extra["confidence"], (int, float)):
        base["confidence"] = max(base["confidence"] or 0, extra["confidence"])
    base["verified"] = base["verified"] or extra["verified"]


def _keep_signalbase(x: dict, payload: dict, now: datetime) -> bool:
    if not isinstance(x, dict) or x.get("signalType") not in (None, "funding_round"):
        return False
    if "vc & investment" in str(x.get("companySubcategory") or "").lower():
        return False
    try:
        seen = datetime.fromisoformat(str(x.get("occurredAt") or x.get("discoveredAt")).replace("Z", "+00:00"))
    except ValueError:
        return False
    since = datetime.combine(date.fromisoformat(payload.get("_since") or (now - LIVE_WINDOW).date().isoformat()),
                             datetime.min.time(), tzinfo=timezone.utc)
    if seen < max(now - LIVE_WINDOW, since):
        return False
    stages = payload.get("stages")
    if stages and _stage_from_signalbase(x.get("roundType")) not in stages:
        return False
    floor = payload.get("min_amount_usd")
    return not floor or (isinstance(x.get("amount"), (int, float)) and x["amount"] >= floor)


def _alexandria_item(got: dict) -> dict:
    """Alexandria's answer for our one request. Live (2026-10-16) it sits at
    data.alexandria[0] = {provider, capability, creditsCost, data: {data,
    next_cursor}}; the docs show it flat, {creditsCost, data: {data, ...}}."""
    data = got.get("data")
    if isinstance(data, dict) and isinstance(data.get("alexandria"), list):
        items = [i for i in data["alexandria"] if isinstance(i, dict)]
        return next((i for i in items if i.get("provider") == "fireround"), items[0] if items else {})
    return got


class FireroundAdapter:
    provider_slug = "fireround"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"fireround does not serve {capability}.")
        out = dict(payload)
        out["days"] = _int(payload, "days", DEFAULT_DAYS, 1, MAX_DAYS)
        out["limit"] = _int(payload, "limit", DEFAULT_LIMIT, 1, MAX_LIMIT)
        out["live_limit"] = _int(payload, "live_limit", DEFAULT_LIVE_LIMIT, 0, MAX_LIVE_LIMIT)
        stages = payload.get("stages") or []
        if not isinstance(stages, list) or any(s not in STAGES for s in stages):
            raise err("invalid_request", f"stages takes a list of: {', '.join(STAGES)}.")
        out["stages"] = stages
        floor = payload.get("min_amount_usd")
        if floor is not None and (isinstance(floor, bool) or not isinstance(floor, (int, float)) or floor < 0):
            raise err("invalid_request", "min_amount_usd must be a number of US dollars, 0 or more.")
        for field in ("query", "sector"):
            v = payload.get(field)
            if v is not None and (not isinstance(v, str) or len(v) > 200):
                raise err("invalid_request", f"{field} must be text of 200 characters at most.")
        out["_since"] = _since(out, datetime.now(timezone.utc).date()).isoformat()
        return out

    def quote(self, capability: str, payload: dict) -> Quote:
        live = payload.get("live_limit", DEFAULT_LIVE_LIMIT)
        pages = _pages(payload.get("limit", DEFAULT_LIMIT))
        return Quote(price_micro=price(_card_usd(pages * PAGE_CREDITS, live > 0, live)))

    def _fireround(self, payload: dict) -> dict:
        """Pages of Alexandria's rounds/search until `limit` rounds or the
        last page. A later page that fails keeps the rounds already read."""
        options = {"since": payload["_since"]}
        if payload["stages"]:
            options["stage"] = ",".join(payload["stages"])
        if payload.get("min_amount_usd"):
            options["min_usd"] = payload["min_amount_usd"] / 1_000_000
        if payload.get("sector"):
            options["sector"] = payload["sector"]
        if payload.get("query"):
            options["q"] = payload["query"]
        headers = {"Authorization": f"Bearer {get_settings().firecrawl_api_key}", "Content-Type": "application/json"}
        rows: list[dict] = []
        credits = 0.0
        cursor, failure = None, None
        for _ in range(_pages(payload["limit"])):
            opts = {**options, "limit": min(PAGE_MAX, payload["limit"] - len(rows))}
            if cursor:
                opts["cursor"] = cursor
            body = {"alexandria": {"provider": "fireround", "capability": "rounds/search", "options": opts}}
            try:
                r = httpx.post(f"{FIRECRAWL_BASE}/scrape", json=body, headers=headers, timeout=TIMEOUT_S)
            except httpx.TimeoutException:
                failure = {"http_status": 408, "error": "fireround timed out"}
                break
            except httpx.HTTPError as e:
                failure = {"http_status": 502, "error": f"firecrawl unreachable: {e.__class__.__name__}"}
                break
            got = parse_json(r)
            if r.status_code >= 400 or got.get("success") is False:
                failure = {"http_status": r.status_code if r.status_code >= 400 else 502,
                           "error": str(got.get("error") or f"firecrawl HTTP {r.status_code}")}
                break
            item = _alexandria_item(got)
            credits += float(item.get("creditsCost") or got.get("creditsCost") or PAGE_CREDITS)
            page = item.get("data")
            page_rows = page.get("data") if isinstance(page, dict) else page
            rows += [d for d in page_rows or [] if isinstance(d, dict)]
            cursor = page.get("next_cursor") if isinstance(page, dict) else None
            if not cursor or len(rows) >= payload["limit"]:
                break
        if failure and not rows:
            return {**failure, "credits": credits}
        out = {"http_status": 200, "rows": rows[:payload["limit"]], "credits": credits}
        if failure:
            out["error"] = failure["error"]
        return out

    def _signalbase(self, payload: dict) -> RawProviderResponse:
        actor_input = {"date_preset": "last_7d", "limit": payload["live_limit"], "page": 1}
        if payload["stages"] and all(s in SIGNALBASE_ROUND for s in payload["stages"]):
            actor_input["round"] = ",".join(r for s in payload["stages"] for r in SIGNALBASE_ROUND[s])
        if payload.get("min_amount_usd"):
            actor_input["amount_min"] = int(payload["min_amount_usd"] * 100)
        if payload.get("query"):
            actor_input["search"] = payload["query"]
        hold = get_settings().cost_plus_hold_factor_bps / 10_000
        cap = (SIGNALBASE_START_USD + SIGNALBASE_ROUND_USD * payload["live_limit"]) * hold
        return run_actor(get_settings().apify_api_token, SIGNALBASE_ACTOR, actor_input, round(cap, 6))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        out: dict = {"fireround": self._fireround(payload),
                     "_payload": {k: payload.get(k) for k in ("_since", "stages", "min_amount_usd")}}
        if payload["live_limit"] > 0:
            sb = self._signalbase(payload)
            out["signalbase"] = {"http_status": sb.status_code, "items": sb.payload.get("items") or [],
                                 "error": sb.payload.get("error")}
            if sb.payload.get("run"):
                out["run"] = sb.payload["run"]
        ms = int((time.monotonic() - started) * 1000)
        fr_ok = out["fireround"]["http_status"] == 200
        sb_ok = out.get("signalbase", {}).get("http_status") == 200
        if fr_ok or sb_ok:
            return RawProviderResponse(200, out, ms)
        return RawProviderResponse(out["fireround"]["http_status"], out, ms)

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        code = response.status_code
        detail = (response.payload.get("fireround") or {}).get("error") if isinstance(response.payload, dict) else None
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail=detail or "fireround timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="fireround rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="firecrawl refused the platform key")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=detail or f"fireround HTTP {code}")
        if self.normalize(capability, response)["rounds"]:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                       detail="no announced rounds match these filters in the window")

    def _counts(self, response: RawProviderResponse) -> tuple[float, bool, int]:
        p = response.payload if isinstance(response.payload, dict) else {}
        credits = float((p.get("fireround") or {}).get("credits") or 0)
        sb = p.get("signalbase")
        return credits, sb is not None and bool(p.get("run")), len((sb or {}).get("items") or [])

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int:
        """The Fireround pages read, plus every round Signalbase billed for,
        merged or not: a round both report still cost the Signalbase row."""
        return price(_card_usd(*self._counts(response)))

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        credits, ran, sb = self._counts(response)
        fireround = credits * CREDIT_USD
        if not ran:
            return round(fireround * 1_000_000), "estimated"
        usage = (response.payload.get("run") or {}).get("usageTotalUsd") or 0
        signalbase = max(float(usage), SIGNALBASE_START_USD + SIGNALBASE_ROUND_USD * sb)
        return round((fireround + signalbase) * 1_000_000), "provisional"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        p = response.payload if isinstance(response.payload, dict) else {}
        payload = p.get("_payload") or {}
        rows = [_fireround_row(r) for r in (p.get("fireround") or {}).get("rows") or []]
        by_domain = {r["company"]["domain"]: r for r in rows if r["company"]["domain"]}
        by_name = {_name_key(r["company"]["name"]): r for r in rows}
        merged = live = 0
        now = datetime.now(timezone.utc)
        for x in (p.get("signalbase") or {}).get("items") or []:
            if not _keep_signalbase(x, payload, now):
                continue
            row = _signalbase_row(x)
            twin = by_domain.get(row["company"]["domain"]) or by_name.get(_name_key(row["company"]["name"]))
            if twin is not None:
                _merge(twin, row)
                merged += 1
                continue
            rows.append(row)
            live += 1
            if row["company"]["domain"]:
                by_domain[row["company"]["domain"]] = row
            by_name[_name_key(row["company"]["name"])] = row
        rows.sort(key=lambda r: (r["announced_on"] or "", r["amount_usd"] or 0), reverse=True)
        errors = {k: v["error"] for k in ("fireround", "signalbase") if (v := p.get(k)) and v.get("error")}
        out = {"rounds": rows,
               "counts": {"rounds": len(rows), "fireround": len(rows) - live, "signalbase_only": live,
                          "confirmed_by_both": merged},
               "provider_items": len(rows)}
        if errors:
            out["degraded"] = errors
        return out
