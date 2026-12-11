"""Google Search Console adapter (2026-11-30): read the customer's own search
performance. The sign-in is Google's OAuth on a page Composio hosts; Composio
keeps and refreshes the token and forwards RouterGrowth's request to Google
(app/adapters/composio.py, lifecycle in app/adapters/connected.py).
RouterGrowth stores a connected-account id and the Google account it belongs
to, never a token.

  searchconsole.accounts    → every Search Console connection the workspace
                              holds, each with its live status. Free.
  searchconsole.account     → a Connect Link for a named connection, its
                              status, or with disconnect:true its removal.
  searchconsole.sites       → GET /webmasters/v3/sites: the properties the
                              connected Google account can read.
  searchconsole.performance → POST /webmasters/v3/sites/{site}/searchAnalytics/query:
                              clicks, impressions, CTR and average position
                              over a range of days, split by query, page,
                              date, country or device, with filters."""

import time
from urllib.parse import quote as urlquote

import httpx

from ..errors import err
from ..pricing import price
from . import composio, googleapi
from .base import Outcome, Quote, RawProviderResponse, Secret
from .connected import Connected

KIND = "searchconsole_account"
TOOLKIT = "google_search_console"
API = "https://www.googleapis.com/webmasters/v3"
CALL_USD = 0.0
DEFAULT_ROWS = 100
MAX_ROWS = 5000
DEFAULT_DAYS = 28
MAX_DAYS = 490
LAG_DAYS = 2

ENDPOINTS: dict[str, list[str]] = {
    "searchconsole.accounts": ["/connected_accounts/{id}"],
    "searchconsole.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "searchconsole.sites": ["/tools/execute/proxy"],
    "searchconsole.performance": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = {"searchconsole.accounts", "searchconsole.account", "searchconsole.sites",
                      "searchconsole.performance"}
PRICING: dict[str, dict[str, int]] = {
    cap: {"base": price(CALL_USD) if CALL_USD and cap in ("searchconsole.sites", "searchconsole.performance") else 0,
          "per_result": 0}
    for cap in ENDPOINTS
}
LIMITS: dict[str, int] = {"searchconsole.performance": DEFAULT_ROWS}

DIMENSIONS: dict[str, str] = {"query": "query", "page": "page", "date": "date", "country": "country", "device": "device",
                              "search_appearance": "searchAppearance"}
SEARCH_TYPES: dict[str, str] = {"web": "web", "image": "image", "video": "video", "news": "news", "discover": "discover",
                                "google_news": "googleNews"}
OPERATORS: dict[str, str] = {"equals": "equals", "not_equals": "notEquals", "contains": "contains",
                             "not_contains": "notContains", "regex": "includingRegex", "not_regex": "excludingRegex"}
PERMISSIONS = {"siteOwner": "owner", "siteFullUser": "full", "siteRestrictedUser": "restricted"}


def site_row(entry: dict) -> dict | None:
    """One property the connection can read, or None for one it cannot."""
    url = str(entry.get("siteUrl") or "").strip()
    permission = PERMISSIONS.get(str(entry.get("permissionLevel") or ""))
    if not url or not permission:
        return None
    domain_property = url.startswith("sc-domain:")
    host = url[len("sc-domain:"):] if domain_property else url.split("://", 1)[-1].split("/", 1)[0]
    return {"site": url, "type": "domain" if domain_property else "url_prefix", "domain": host.lower(), "permission": permission}


def is_site_id(value: str) -> bool:
    """Whether a site is written the way Google names a property."""
    return value.startswith("sc-domain:") or value.startswith("http://") or value.startswith("https://")


def pick_site(wanted: str, sites: list[dict]) -> dict | None:
    """The property a bare domain means: its domain property, else the
    URL-prefix property on that host (https first, then www)."""
    host = wanted.lower().strip().strip("/")
    host = host[4:] if host.startswith("www.") else host
    ranked = []
    for s in sites:
        domain = s["domain"][4:] if s["domain"].startswith("www.") else s["domain"]
        if domain != host:
            continue
        rank = (0 if s["type"] == "domain" else 1, 0 if s["site"].startswith("https://") else 1,
                0 if not s["domain"].startswith("www.") else 1, len(s["site"]))
        ranked.append((rank, s))
    return min(ranked, key=lambda pair: pair[0])[1] if ranked else None


def _names(sites: list[dict]) -> str:
    shown = ", ".join(s["site"] for s in sites[:12])
    return shown + (f" and {len(sites) - 12} more" if len(sites) > 12 else "")


def _filters(raw) -> list[dict]:
    if raw in (None, []):
        return []
    if not isinstance(raw, list) or len(raw) > 10:
        raise err("invalid_request", "filters must be a list of at most 10 {dimension, operator, expression} objects.")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise err("invalid_request", f"filters[{i}] must be an object with dimension, operator and expression.")
        dimension, operator = str(item.get("dimension") or "").strip(), str(item.get("operator") or "contains").strip()
        expression = str(item.get("expression") or "").strip()
        if dimension not in DIMENSIONS or dimension == "date":
            raise err("invalid_request", f"filters[{i}].dimension must be one of query, page, country, device, search_appearance.")
        if operator not in OPERATORS:
            raise err("invalid_request", f"filters[{i}].operator must be one of {', '.join(OPERATORS)}.")
        if not expression or len(expression) > 2000:
            raise err("invalid_request", f"filters[{i}].expression is required: the text, URL or pattern to match.")
        out.append({"dimension": DIMENSIONS[dimension], "operator": OPERATORS[operator], "expression": expression})
    return out


class SearchConsoleAdapter(Connected):
    provider_slug = "searchconsole"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "searchconsole"
    APP, USE = "Google Search Console", "searchconsole.performance"
    HOLDER = "the Google account that has the site in Search Console"
    IDENTITY = ("google_account",)
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _identify(self, connected_account_id: str, user: str) -> dict:
        code, body = composio.proxy(connected_account_id, user, "GET", googleapi.USERINFO)
        who = googleapi.signed_in_as(body) if code == 200 else ""
        return {"google_account": who} if who else {}

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"searchconsole does not serve {capability}.")
        if self.is_connection(capability):
            return self.validate_connection(capability, payload)
        self._org()
        out = self.bound(payload)
        if capability == "searchconsole.sites":
            return out
        site = payload.get("site")
        if site is not None and (not isinstance(site, str) or len(site) > 500):
            raise err("invalid_request", "site must be one property: \"sc-domain:acme.com\", \"https://www.acme.com/\" or a "
                                         "bare domain like \"acme.com\".")
        dims = payload.get("dimensions", ["query"])
        dims = [dims] if isinstance(dims, str) else dims
        if not isinstance(dims, list) or len(dims) > 4 or any(d not in DIMENSIONS for d in dims) or len(set(dims)) != len(dims):
            raise err("invalid_request", f"dimensions must be a list of up to 4 of: {', '.join(DIMENSIONS)}. An empty list "
                                         "returns the site's totals as one row.")
        if "search_appearance" in dims and len(dims) > 1:
            raise err("invalid_request", "search_appearance cannot be combined with another dimension: Google reports it alone.")
        kind = str(payload.get("search_type") or "web")
        if kind not in SEARCH_TYPES:
            raise err("invalid_request", f"search_type must be one of {', '.join(SEARCH_TYPES)}.")
        limit, offset = payload.get("limit", DEFAULT_ROWS), payload.get("offset", 0)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ROWS:
            raise err("invalid_request", f"limit must be a whole number from 1 to {MAX_ROWS}.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise err("invalid_request", "offset must be a whole number, 0 or more.")
        start, end = googleapi.date_range(payload, default_days=DEFAULT_DAYS, max_days=MAX_DAYS, lag_days=LAG_DAYS)
        return {**out, "site": (site or "").strip(), "dimensions": dims, "search_type": kind, "limit": limit, "offset": offset,
                "start_date": start, "end_date": end, "_filters": _filters(payload.get("filters"))}

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if self.is_connection(capability):
                code, body = self.execute_connection(capability, payload)
            elif capability == "searchconsole.sites":
                code, body = self._execute_sites(payload)
            else:
                code, body = self._execute_performance(payload)
        except httpx.TimeoutException:
            code, body = 408, {"error": "composio timed out"}
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def _sites(self, row: dict) -> tuple[int, dict, list[dict]]:
        code, body = self._proxy(row, "GET", f"{API}/sites")
        entries = googleapi.data(body).get("siteEntry") if code == 200 else None
        every = [e for e in (entries or []) if isinstance(e, dict)]
        sites = sorted((s for s in map(site_row, every) if s), key=lambda s: (s["domain"], s["type"], s["site"]))
        return code, {**body, "_unverified": len(every) - len(sites)}, sites

    def _execute_sites(self, payload: dict) -> tuple[int, dict]:
        row, refusal = self._active(payload)
        if refusal:
            return refusal
        code, body, sites = self._sites(row)
        return code, {**body, "_sites": sites, "_google_account": (row["meta"] or {}).get("google_account") or ""}

    def _execute_performance(self, payload: dict) -> tuple[int, dict]:
        row, refusal = self._active(payload)
        if refusal:
            return refusal
        site = payload["site"]
        if not is_site_id(site):
            code, body, sites = self._sites(row)
            if code != 200:
                return code, body
            if not sites:
                raise err("invalid_request", f"The Google account behind \"{row['name']}\" has no verified site in Search "
                                             "Console: verify one there, or connect the account that owns it.")
            if site:
                found = pick_site(site, sites)
                if not found:
                    raise err("invalid_request", f"\"{site}\" is not a Search Console property of the connection "
                                                 f"\"{row['name']}\". It can read: {_names(sites)}.")
            elif len(sites) == 1:
                found = sites[0]
            else:
                raise err("invalid_request", f"The connection \"{row['name']}\" can read {len(sites)} properties: pass site "
                                             f"with one of {_names(sites)}.")
            site = found["site"]
        request: dict = {"startDate": payload["start_date"], "endDate": payload["end_date"],
                         "dimensions": [DIMENSIONS[d] for d in payload["dimensions"]], "type": SEARCH_TYPES[payload["search_type"]],
                         "rowLimit": payload["limit"], "startRow": payload["offset"]}
        if payload["_filters"]:
            request["dimensionFilterGroups"] = [{"groupType": "and", "filters": payload["_filters"]}]
        code, body = self._proxy(row, "POST", f"{API}/sites/{urlquote(site, safe='')}/searchAnalytics/query", body=request)
        return code, {**body, "_site": site, "_request": {k: payload[k] for k in
                                                           ("dimensions", "search_type", "limit", "offset", "start_date", "end_date")}}

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        decided = self.classify_connection(capability, response)
        if decided:
            return decided
        body, code = response.payload, response.status_code
        name = body.get("_name") or "main"
        if code >= 400:
            what = f"the site {body['_site']}" if body.get("_site") else "its Search Console properties"
            return googleapi.refused(self.APP, self.NS, name, code, body, what)
        if capability == "searchconsole.sites":
            if body.get("_sites"):
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=False, detail="this Google account has no verified site in Search Console")
        rows = googleapi.data(body).get("rows")
        if isinstance(rows, list) and rows:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=False, detail="Search Console has no data for this site, range and filters")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if self.is_connection(capability) or response.status_code >= 400:
            return 0, "estimated"
        return round(CALL_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if self.is_connection(capability):
            return self.normalize_connection(capability, b)
        if capability == "searchconsole.sites":
            sites = b.get("_sites") or []
            skipped = b.get("_unverified") or 0
            note = (f"{skipped} unverified propert{'y is' if skipped == 1 else 'ies are'} left out: Search Console "
                    "reports nothing for a site until it is verified.") if skipped else ""
            return {"account": b.get("_name") or "", "google_account": b.get("_google_account") or "", "sites": sites,
                    "count": len(sites), "note": note}
        asked = b.get("_request") or {}
        dims = asked.get("dimensions") or []
        rows = []
        for r in googleapi.data(b).get("rows") or []:
            if not isinstance(r, dict):
                continue
            keys = r.get("keys") if isinstance(r.get("keys"), list) else []
            row = {dim: str(keys[i]) if i < len(keys) else "" for i, dim in enumerate(dims)}
            row.update({"clicks": int(r.get("clicks") or 0), "impressions": int(r.get("impressions") or 0),
                        "ctr": round(float(r.get("ctr") or 0), 4), "position": round(float(r.get("position") or 0), 1)})
            rows.append(row)
        full = len(rows) >= (asked.get("limit") or DEFAULT_ROWS)
        note = (f"{len(rows)} rows is the limit asked for: send offset {(asked.get('offset') or 0) + len(rows)} for the next "
                "ones.") if full and dims else ""
        return {"account": b.get("_name") or "", "site": b.get("_site") or "", "start_date": asked.get("start_date") or "",
                "end_date": asked.get("end_date") or "", "search_type": asked.get("search_type") or "web",
                "dimensions": dims, "rows": rows, "count": len(rows), "note": note}
