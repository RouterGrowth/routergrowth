"""Live Firecrawl adapter (2026-09-01): any URL to clean markdown, plus a web
search that can return page content.

  web.scrape → POST https://api.firecrawl.dev/v2/scrape  (markdown, main content)
  web.search → POST https://api.firecrawl.dev/v2/search  (titles, URLs, descriptions)"""

import time

import httpx

from .. import extract_templates, search_filters
from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.firecrawl.dev/v2"
TIMEOUT_S = 90
CREDIT_USD = 0.0
DEFAULT_LIMIT = 10
MAX_LIMIT = 20

ENDPOINTS: dict[str, list[str]] = {"web.scrape": ["/scrape"], "web.search": ["/search"], "web.extract": ["/scrape"],
                                   "news.search": ["/search"]}
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_WAIT_S, RETRY_WAIT_MAX_S = 2.0, 10.0


def _retry_after(r) -> float:
    """Seconds to wait before the one retry: the provider's Retry-After when it
    sends a number, capped so a worker never sleeps long, else a short default."""
    try:
        return min(max(float(r.headers.get("Retry-After", RETRY_WAIT_S)), 0.0), RETRY_WAIT_MAX_S)
    except (TypeError, ValueError, AttributeError):
        return RETRY_WAIT_S
VERIFIED: set[str] = {"web.scrape", "web.search", "web.extract", "news.search"}
PRICING: dict[str, dict[str, int]] = {
    "web.scrape": {"base": price(0 * CREDIT_USD), "per_result": 0},
    "web.search": {"base": price(0 * CREDIT_USD), "per_result": 0},
    "web.extract": {"base": price(0 * CREDIT_USD), "per_result": 0},
    "news.search": {"base": price(0 * CREDIT_USD), "per_result": 0},
}
EXTRACT_CREDITS = 5
PDF_MAX_PAGES = 20


def _is_pdf_url(p: dict) -> bool:
    from urllib.parse import urlparse
    return urlparse(str(p.get("url") or "")).path.lower().endswith(".pdf")


def _page_credits(p: dict) -> int:
    """Credits the page part of a scrape is quoted at: the PDF page cap, else 1."""
    return PDF_MAX_PAGES if _is_pdf_url(p) else 1


def _search_credits(p: dict) -> int:
    """2 credits per 10 results asked for."""
    return 2 * -(-_limit(p) // 10)


def _limit(p: dict) -> int:
    return max(1, min(int(p.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))


def _plain_url(value) -> str:
    """Firecrawl sometimes hands a field back as a markdown link, [host](https://host);
    keep the URL inside, and the value as is otherwise."""
    s = str(value or "").strip()
    if s.startswith("[") and "](" in s and s.endswith(")"):
        s = s[s.index("](") + 2:-1]
    return s


def _iso_date(value) -> str:
    """Firecrawl news dates arrive as 'Aug 21, 2025' or '2 days ago'; ISO when the text carries a date, else as given."""
    from datetime import datetime
    s = str(value or "").strip()
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%d %b %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s


def _host(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(_plain_url(url)).netloc


def _body(capability: str, p: dict) -> dict:
    pdf = [{"type": "pdf", "maxPages": _page_credits(p)}]
    if capability == "web.scrape":
        return {"url": str(p["url"]).strip(), "formats": ["markdown"], "onlyMainContent": True, "parsers": pdf}
    if capability == "web.extract":
        _, schema, prompt = extract_templates.resolve(p.get("template"), p.get("schema"), p.get("prompt"))
        return {"url": str(p["url"]).strip(), "onlyMainContent": True, "parsers": pdf,
                "formats": ["markdown", {"type": "json", "schema": schema, "prompt": prompt}]}
    if capability == "news.search":
        return {"query": str(p["query"]).strip()[:500], "limit": _limit(p), "sources": [{"type": "news"}]}
    return {"query": search_filters.google_query(p, max_len=500), "limit": _limit(p)}


class FirecrawlAdapter:
    provider_slug = "firecrawl"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"firecrawl does not serve {capability}.")
        if capability in ("web.scrape", "web.extract"):
            url = str(payload.get("url") or "")
            if not url.startswith(("http://", "https://")):
                raise err("invalid_request", "url must be absolute (start with http:// or https://).")
            if capability == "web.extract":
                try:
                    extract_templates.resolve(payload.get("template"), payload.get("schema"), payload.get("prompt"))
                except ValueError as e:
                    raise err("invalid_request", str(e))
        elif not str(payload.get("query") or "").strip():
            raise err("invalid_request", "query is required.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=price(self._credits(capability, payload) * CREDIT_USD))

    def _credits(self, capability: str, payload: dict, pages: int | None = None) -> int:
        """Credits a call is quoted at, or billed at when the parsed PDF pages are known."""
        if capability in ("web.scrape", "web.extract"):
            page = _page_credits(payload) if pages is None else max(1, min(pages, _page_credits(payload)))
            return page + (EXTRACT_CREDITS - 1 if capability == "web.extract" else 0)
        return _search_credits(payload)

    @staticmethod
    def _pdf_pages(response: RawProviderResponse) -> int | None:
        data = response.payload.get("data")
        meta = (data.get("metadata") or {}) if isinstance(data, dict) else {}
        if "pdf" not in str(meta.get("contentType") or "").lower() and not meta.get("numPages"):
            return None
        try:
            return int(meta.get("numPages") or 1)
        except (TypeError, ValueError):
            return 1

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """A PDF URL quoted for the page cap pays for the pages parsed."""
        if capability not in ("web.scrape", "web.extract") or not _is_pdf_url(payload):
            return None
        return price(self._credits(capability, payload, self._pdf_pages(response) or 0) * CREDIT_USD)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        url = f"{API_BASE}{ENDPOINTS[capability][0]}"
        request = dict(json=_body(capability, payload),
                       headers={"Authorization": f"Bearer {get_settings().firecrawl_api_key}",
                                "Content-Type": "application/json"},
                       timeout=TIMEOUT_S)
        try:
            r = httpx.post(url, **request)
            if r.status_code in RETRY_STATUSES:
                time.sleep(_retry_after(r))
                r = httpx.post(url, **request)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "firecrawl timed out"}, int((time.monotonic() - started) * 1000))
        body = parse_json(r)
        if capability == "web.extract" and isinstance(body, dict):
            body["_template"] = extract_templates.resolve(payload.get("template"), payload.get("schema"), payload.get("prompt"))[0]
        return RawProviderResponse(r.status_code, body, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = str(body.get("error") or body.get("message") or "")[:200]
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "no content")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="firecrawl timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="firecrawl rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="firecrawl rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="firecrawl platform account is out of credits")
        if code == 404:
            return no_match
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"firecrawl HTTP {code}: {detail}")
        if body.get("success") is False:
            return Outcome("provider_error", billable=False, detail=f"firecrawl: {detail or 'request failed'}")
        data = body.get("data")
        if capability == "web.scrape":
            markdown = (data or {}).get("markdown") if isinstance(data, dict) else None
            status = ((data or {}).get("metadata") or {}).get("statusCode") if isinstance(data, dict) else None
            if markdown and str(markdown).strip() and (status is None or int(status) < 400):
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=True,
                           detail=f"the site answered HTTP {status}" if status and int(status) >= 400
                           else "the page has no readable content")
        if capability == "web.extract":
            extracted = (data or {}).get("json") if isinstance(data, dict) else None
            records = extracted.get("records") if isinstance(extracted, dict) else None
            if isinstance(records, list) and any(isinstance(r, dict) and r for r in records):
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=False, detail="the page yielded no records for this template")
        if capability == "news.search":
            news = (data or {}).get("news") if isinstance(data, dict) else None
            return Outcome("succeeded", billable=True) if news else no_match
        web = (data or {}).get("web") if isinstance(data, dict) else (data if isinstance(data, list) else None)
        return Outcome("succeeded", billable=True) if web else no_match

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code >= 400:
            return 0, "estimated"
        used = response.payload.get("creditsUsed")
        if used is None:
            if capability in ("web.scrape", "web.extract"):
                pages = self._pdf_pages(response)
                used = self._credits(capability, payload, pages if pages is not None else 1)
            else:
                used = _search_credits(payload)
        return round(float(used) * CREDIT_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        data = response.payload.get("data") or {}
        if capability == "web.extract":
            meta = data.get("metadata") or {}
            extracted = data.get("json") if isinstance(data.get("json"), dict) else {}
            url = meta.get("sourceURL") or meta.get("url") or ""
            page_date = str(extracted.get("page_date") or meta.get("publishedTime") or meta.get("article:published_time") or "")[:10]
            records = []
            for r in extracted.get("records") or []:
                if isinstance(r, dict) and r:
                    records.append({**r, "source_url": url, "source_date": page_date or r.get("as_of_date") or r.get("event_date") or r.get("posted_date") or ""})
            return {"url": url, "title": " ".join(str(meta.get("title") or meta.get("ogTitle") or "").split()),
                    "template": response.payload.get("_template") or "", "page_date": page_date,
                    "organization": extracted.get("organization") or "", "headline": extracted.get("headline") or "",
                    "records": records, "provider_items": len(records),
                    "markdown": (data.get("markdown") or "")[:20_000]}
        if capability == "web.scrape":
            meta = data.get("metadata") or {}
            return {"url": meta.get("sourceURL") or meta.get("url") or "",
                    "title": meta.get("title") or meta.get("ogTitle") or "",
                    "description": meta.get("description") or "",
                    "language": meta.get("language") or "",
                    "status_code": meta.get("statusCode"),
                    "markdown": data.get("markdown") or ""}
        if capability == "news.search":
            articles = []
            for i, it in enumerate((data.get("news") if isinstance(data, dict) else None) or []):
                if not isinstance(it, dict):
                    continue
                url = _plain_url(it.get("url"))
                domain = _host(url)
                articles.append({"title": it.get("title") or "", "url": url, "source": domain, "domain": domain,
                                 "snippet": it.get("snippet") or "", "published_at": _iso_date(it.get("date")),
                                 "image_url": it.get("imageUrl") or ""})
            return {"query": "", "articles": articles, "provider_items": len(articles)}
        web = data.get("web") if isinstance(data, dict) else data
        results = []
        for i, it in enumerate(web or []):
            if not isinstance(it, dict):
                continue
            row = {"position": it.get("position") or i + 1, "title": it.get("title") or "",
                   "url": it.get("url") or "", "snippet": it.get("description") or ""}
            if it.get("markdown"):
                row["markdown"] = it["markdown"]
            results.append(row)
        return {"query": "", "results": results, "provider_items": len(results)}
