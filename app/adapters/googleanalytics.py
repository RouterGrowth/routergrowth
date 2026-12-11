"""Google Analytics adapter (2026-11-30): read the customer's own GA4
properties. The sign-in is Google's OAuth on a page Composio hosts; Composio
keeps and refreshes the token and forwards RouterGrowth's request to Google
(app/adapters/composio.py, lifecycle in app/adapters/connected.py).
RouterGrowth stores a connected-account id and the Google account it belongs
to, never a token.

  googleanalytics.accounts   → every Analytics connection the workspace
                               holds, each with its live status. Free.
  googleanalytics.account    → a Connect Link for a named connection, its
                               status, or with disconnect:true its removal.
  googleanalytics.properties → GET analyticsadmin /v1beta/accountSummaries:
                               the GA4 properties the Google account can read.
  googleanalytics.report     → POST analyticsdata /v1beta/properties/{id}:runReport:
                               any metrics by any dimensions over a range of
                               days, with filters, ordering and totals."""

import re
import time

import httpx

from ..errors import err
from ..pricing import price
from . import composio, googleapi
from .base import Outcome, Quote, RawProviderResponse, Secret
from .connected import Connected

KIND = "googleanalytics_account"
TOOLKIT = "google_analytics"
ADMIN = "https://analyticsadmin.googleapis.com/v1beta"
DATA = "https://analyticsdata.googleapis.com/v1beta"
CALL_USD = 0.0
DEFAULT_ROWS = 100
MAX_ROWS = 5000
DEFAULT_DAYS = 28
MAX_DAYS = 1096
LAG_DAYS = 1
MAX_METRICS, MAX_DIMENSIONS = 10, 9

ENDPOINTS: dict[str, list[str]] = {
    "googleanalytics.accounts": ["/connected_accounts/{id}"],
    "googleanalytics.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "googleanalytics.properties": ["/tools/execute/proxy"],
    "googleanalytics.report": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = {"googleanalytics.account", "googleanalytics.accounts"}
PRICING: dict[str, dict[str, int]] = {
    cap: {"base": price(CALL_USD) if CALL_USD and cap in ("googleanalytics.properties", "googleanalytics.report") else 0,
          "per_result": 0}
    for cap in ENDPOINTS
}
LIMITS: dict[str, int] = {"googleanalytics.report": DEFAULT_ROWS}

METRICS: dict[str, str] = {
    "users": "activeUsers", "active_users": "activeUsers", "new_users": "newUsers", "total_users": "totalUsers",
    "views": "screenPageViews", "page_views": "screenPageViews", "engaged_sessions": "engagedSessions",
    "engagement_rate": "engagementRate", "bounce_rate": "bounceRate", "avg_session_duration": "averageSessionDuration",
    "events": "eventCount", "key_events": "keyEvents", "conversions": "keyEvents", "revenue": "totalRevenue",
}
DIMENSIONS: dict[str, str] = {
    "channel": "sessionDefaultChannelGroup", "source": "sessionSource", "medium": "sessionMedium",
    "source_medium": "sessionSourceMedium", "campaign": "sessionCampaignName", "page": "pagePath", "page_title": "pageTitle",
    "landing_page": "landingPage", "device": "deviceCategory", "event": "eventName", "month": "yearMonth",
}
OPERATORS: dict[str, tuple[str, bool]] = {
    "equals": ("EXACT", False), "not_equals": ("EXACT", True), "contains": ("CONTAINS", False),
    "not_contains": ("CONTAINS", True), "begins_with": ("BEGINS_WITH", False), "ends_with": ("ENDS_WITH", False),
    "regex": ("FULL_REGEXP", False), "not_regex": ("FULL_REGEXP", True),
}
DEFAULT_METRICS = ["sessions", "users", "views"]
DEFAULT_DIMENSIONS = ["date"]

_API_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}(:[A-Za-z0-9_]{1,80})?$")
_PROPERTY = re.compile(r"^(?:properties/)?(\d{4,20})$")


def _names(raw, field: str, default: list[str], aliases: dict[str, str], most: int, least: int) -> list[tuple[str, str]]:
    """The metrics or dimensions of a report as (the caller's name, GA4's name)."""
    values = default if raw is None else [raw] if isinstance(raw, str) else raw
    if not isinstance(values, list) or not least <= len(values) <= most or any(not isinstance(v, str) for v in values):
        raise err("invalid_request", f"{field} must be a list of {least} to {most} names.")
    out, seen = [], set()
    for value in values:
        written = value.strip()
        api = aliases.get(written, written)
        if not _API_NAME.fullmatch(api):
            raise err("invalid_request", f"{field}: \"{value}\" is not a GA4 name. Use GA4's API names (e.g. sessions, "
                                         f"activeUsers, pagePath) or one of: {', '.join(sorted(aliases))}.")
        if api in seen:
            raise err("invalid_request", f"{field} names \"{value}\" twice.")
        seen.add(api)
        out.append((written, api))
    return out


def _filter(raw, dims: dict[str, str]) -> dict | None:
    if raw in (None, []):
        return None
    if not isinstance(raw, list) or len(raw) > 10:
        raise err("invalid_request", "filters must be a list of at most 10 {dimension, operator, value} objects.")
    expressions = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise err("invalid_request", f"filters[{i}] must be an object with dimension, operator and value.")
        written, operator = str(item.get("dimension") or "").strip(), str(item.get("operator") or "equals").strip()
        value = str(item.get("value") if item.get("value") is not None else "").strip()
        api = dims.get(written, DIMENSIONS.get(written, written))
        if not _API_NAME.fullmatch(api):
            raise err("invalid_request", f"filters[{i}].dimension \"{written}\" is not a GA4 dimension name.")
        if operator not in OPERATORS:
            raise err("invalid_request", f"filters[{i}].operator must be one of {', '.join(OPERATORS)}.")
        if not value or len(value) > 1000:
            raise err("invalid_request", f"filters[{i}].value is required: the text or pattern to match.")
        match, negated = OPERATORS[operator]
        one = {"filter": {"fieldName": api, "stringFilter": {"matchType": match, "value": value, "caseSensitive": False}}}
        expressions.append({"notExpression": one} if negated else one)
    return {"andGroup": {"expressions": expressions}}


def property_rows(summaries) -> list[dict]:
    """The GA4 properties in an accountSummaries answer."""
    out = []
    for account in summaries or []:
        if not isinstance(account, dict):
            continue
        for p in account.get("propertySummaries") or []:
            found = _PROPERTY.fullmatch(str(p.get("property") or "")) if isinstance(p, dict) else None
            if found:
                out.append({"property": f"properties/{found.group(1)}", "property_id": found.group(1),
                            "name": str(p.get("displayName") or ""), "account": str(account.get("displayName") or "")})
    return sorted(out, key=lambda p: (p["account"].lower(), p["name"].lower(), p["property_id"]))


def pick_property(wanted: str, properties: list[dict]) -> dict | None:
    """The property a name means: the one called exactly that, else the only one whose name contains it."""
    want = wanted.strip().lower()
    exact = [p for p in properties if p["name"].lower() == want]
    if len(exact) == 1:
        return exact[0]
    partial = [p for p in properties if want in p["name"].lower()]
    return partial[0] if len(partial) == 1 and not exact else None


def _listed(properties: list[dict]) -> str:
    shown = ", ".join(f"{p['name']} ({p['property_id']})" for p in properties[:12])
    return shown + (f" and {len(properties) - 12} more" if len(properties) > 12 else "")


def _number(value) -> int | float:
    text = str(value if value is not None else "0")
    try:
        return int(text)
    except ValueError:
        try:
            return round(float(text), 4)
        except ValueError:
            return 0


class GoogleAnalyticsAdapter(Connected):
    provider_slug = "googleanalytics"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "googleanalytics"
    APP, USE = "Google Analytics", "googleanalytics.report"
    HOLDER = "a Google account with a role on the Analytics property"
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
            raise err("provider_not_available", f"googleanalytics does not serve {capability}.")
        if self.is_connection(capability):
            return self.validate_connection(capability, payload)
        self._org()
        out = self.bound(payload)
        if capability == "googleanalytics.properties":
            return out
        wanted = payload.get("property")
        if wanted is not None and (not isinstance(wanted, (str, int)) or isinstance(wanted, bool) or len(str(wanted)) > 200):
            raise err("invalid_request", "property must be one GA4 property: \"properties/123456789\", the number alone, or "
                                         "its name in Analytics.")
        metrics = _names(payload.get("metrics"), "metrics", DEFAULT_METRICS, METRICS, MAX_METRICS, 1)
        dims = _names(payload.get("dimensions"), "dimensions", DEFAULT_DIMENSIONS, DIMENSIONS, MAX_DIMENSIONS, 0)
        if {m for m, _ in metrics} & {d for d, _ in dims}:
            raise err("invalid_request", "A name cannot be both a metric and a dimension of the same report.")
        limit, offset = payload.get("limit", DEFAULT_ROWS), payload.get("offset", 0)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ROWS:
            raise err("invalid_request", f"limit must be a whole number from 1 to {MAX_ROWS}.")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise err("invalid_request", "offset must be a whole number, 0 or more.")
        written = {name: api for name, api in metrics + dims}
        order_by, order = payload.get("order_by"), str(payload.get("order") or "").strip().lower()
        if order_by is not None and (not isinstance(order_by, str) or order_by.strip() not in written):
            raise err("invalid_request", "order_by must be one of the report's own metrics or dimensions.")
        if order not in ("", "asc", "desc"):
            raise err("invalid_request", "order must be \"asc\" or \"desc\".")
        if order_by is None:
            order_by = "date" if "date" in written else metrics[0][0]
            order = order or ("asc" if order_by == "date" else "desc")
        order_by = order_by.strip()
        is_metric = order_by in {name for name, _ in metrics}
        start, end = googleapi.date_range(payload, default_days=DEFAULT_DAYS, max_days=MAX_DAYS, lag_days=LAG_DAYS)
        return {**out, "property": str(wanted if wanted is not None else "").strip(), "_metrics": metrics, "_dimensions": dims,
                "limit": limit, "offset": offset, "start_date": start, "end_date": end,
                "_filter": _filter(payload.get("filters"), {name: api for name, api in dims}),
                "_order": {"name": written[order_by], "metric": is_metric, "desc": (order or ("desc" if is_metric else "asc")) == "desc"}}

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if self.is_connection(capability):
                code, body = self.execute_connection(capability, payload)
            elif capability == "googleanalytics.properties":
                code, body = self._execute_properties(payload)
            else:
                code, body = self._execute_report(payload)
        except httpx.TimeoutException:
            code, body = 408, {"error": "composio timed out"}
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def _properties(self, row: dict) -> tuple[int, dict, list[dict]]:
        code, body = self._proxy(row, "GET", f"{ADMIN}/accountSummaries", query={"pageSize": 200})
        inner = googleapi.data(body)
        properties = property_rows(inner.get("accountSummaries")) if code == 200 else []
        return code, {**body, "_more": bool(inner.get("nextPageToken"))}, properties

    def _execute_properties(self, payload: dict) -> tuple[int, dict]:
        row, refusal = self._active(payload)
        if refusal:
            return refusal
        code, body, properties = self._properties(row)
        return code, {**body, "_properties": properties, "_google_account": (row["meta"] or {}).get("google_account") or ""}

    def _execute_report(self, payload: dict) -> tuple[int, dict]:
        row, refusal = self._active(payload)
        if refusal:
            return refusal
        wanted, name = payload["property"], ""
        direct = _PROPERTY.fullmatch(wanted)
        if direct:
            property_id = direct.group(1)
        else:
            code, body, properties = self._properties(row)
            if code != 200:
                return code, body
            if not properties:
                raise err("invalid_request", f"The Google account behind \"{row['name']}\" can read no GA4 property: give it "
                                             "a role on one in Analytics, or connect the account that has it.")
            if wanted:
                found = pick_property(wanted, properties)
                if not found:
                    raise err("invalid_request", f"\"{wanted}\" does not name one GA4 property of the connection "
                                                 f"\"{row['name']}\". It can read: {_listed(properties)}.")
            elif len(properties) == 1:
                found = properties[0]
            else:
                raise err("invalid_request", f"The connection \"{row['name']}\" can read {len(properties)} properties: pass "
                                             f"property with one of {_listed(properties)}.")
            property_id, name = found["property_id"], found["name"]
        order = payload["_order"]
        request: dict = {
            "dateRanges": [{"startDate": payload["start_date"], "endDate": payload["end_date"]}],
            "metrics": [{"name": api} for _, api in payload["_metrics"]],
            "dimensions": [{"name": api} for _, api in payload["_dimensions"]],
            "limit": payload["limit"], "offset": payload["offset"], "metricAggregations": ["TOTAL"],
            "orderBys": [{"desc": order["desc"], **({"metric": {"metricName": order["name"]}} if order["metric"]
                                                    else {"dimension": {"dimensionName": order["name"]}})}],
        }
        if payload["_filter"]:
            request["dimensionFilter"] = payload["_filter"]
        code, body = self._proxy(row, "POST", f"{DATA}/properties/{property_id}:runReport", body=request)
        return code, {**body, "_property": f"properties/{property_id}", "_property_name": name,
                      "_request": {"metrics": [m for m, _ in payload["_metrics"]], "dimensions": [d for d, _ in payload["_dimensions"]],
                                   "date_dimensions": [d for d, api in payload["_dimensions"] if api == "date"],
                                   "limit": payload["limit"], "offset": payload["offset"],
                                   "start_date": payload["start_date"], "end_date": payload["end_date"]}}

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        decided = self.classify_connection(capability, response)
        if decided:
            return decided
        body, code = response.payload, response.status_code
        name = body.get("_name") or "main"
        if code >= 400:
            what = f"the property {body['_property']}" if body.get("_property") else "its Analytics properties"
            return googleapi.refused(self.APP, self.NS, name, code, body, what)
        if capability == "googleanalytics.properties":
            if body.get("_properties"):
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=False, detail="this Google account can read no GA4 property")
        rows = googleapi.data(body).get("rows")
        if isinstance(rows, list) and rows:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=False, detail="Analytics has no data for this property, range and filters")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if self.is_connection(capability) or response.status_code >= 400:
            return 0, "estimated"
        return round(CALL_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if self.is_connection(capability):
            return self.normalize_connection(capability, b)
        if capability == "googleanalytics.properties":
            properties = b.get("_properties") or []
            note = "More than 200 properties: the first 200 are listed." if b.get("_more") else ""
            return {"account": b.get("_name") or "", "google_account": b.get("_google_account") or "",
                    "properties": properties, "count": len(properties), "note": note}
        asked, inner = b.get("_request") or {}, googleapi.data(b)
        metrics, dims, days = asked.get("metrics") or [], asked.get("dimensions") or [], set(asked.get("date_dimensions") or [])

        def cells(values, names, as_number: bool) -> dict:
            out = {}
            for i, written in enumerate(names):
                raw = values[i].get("value") if i < len(values) and isinstance(values[i], dict) else None
                if as_number:
                    out[written] = _number(raw)
                else:
                    text = str(raw if raw is not None else "")
                    out[written] = f"{text[:4]}-{text[4:6]}-{text[6:]}" if written in days and len(text) == 8 and text.isdigit() else text
            return out

        rows = []
        for r in inner.get("rows") or []:
            if isinstance(r, dict):
                rows.append({**cells(r.get("dimensionValues") or [], dims, False), **cells(r.get("metricValues") or [], metrics, True)})
        totals_row = next((t for t in inner.get("totals") or [] if isinstance(t, dict)), None)
        totals = cells(totals_row.get("metricValues") or [], metrics, True) if totals_row else {}
        total_rows = inner.get("rowCount") if isinstance(inner.get("rowCount"), int) else len(rows)
        seen = (asked.get("offset") or 0) + len(rows)
        note = f"{total_rows} rows in all: send offset {seen} for the next ones." if total_rows > seen else ""
        meta = inner.get("metadata") if isinstance(inner.get("metadata"), dict) else {}
        return {"account": b.get("_name") or "", "property": b.get("_property") or "", "property_name": b.get("_property_name") or "",
                "start_date": asked.get("start_date") or "", "end_date": asked.get("end_date") or "",
                "metrics": metrics, "dimensions": dims, "rows": rows, "count": len(rows), "total_rows": total_rows,
                "totals": totals, "timezone": str(meta.get("timeZone") or ""), "currency": str(meta.get("currencyCode") or ""),
                "note": note}
