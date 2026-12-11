"""Google Ads adapter (2026-12-03): run the customer's own Google Ads account from the agent.
The sign-in is Google's OAuth on a page Composio hosts (toolkit `googleads`); Composio keeps and
refreshes the token and forwards RouterGrowth's request to the Google Ads REST API
(app/adapters/composio.py, lifecycle in app/adapters/connected.py). RouterGrowth stores a
connected-account id and the Google account it belongs to, never a token.

  googleads.accounts   → every Google Ads connection the workspace holds. Free.
  googleads.account    → a Connect Link for a named connection, its status, or its removal.
  googleads.customers  → GET customers:listAccessibleCustomers, then each one's name, currency,
                         time zone and whether it is a manager account.
  googleads.report     → POST customers/{id}/googleAds:search with a fixed GAQL per level
                         (campaign, ad_group, ad, keyword): impressions, clicks, cost, conversions,
                         conversion value, CTR, CPC, cost per conversion over a date range.
  googleads.campaign   → POST customers/{id}/campaigns:mutate (status) and campaignBudgets:mutate
                         (daily budget): pause, enable, or set a campaign's daily budget. With
                         dry_run Google validates the change and applies nothing."""

import re
import time

import httpx

from ..errors import err
from ..pricing import price
from . import composio, googleapi
from .base import Outcome, Quote, RawProviderResponse, Secret
from .connected import Connected

KIND = "googleads_account"
TOOLKIT = "googleads"
API = "https://googleads.googleapis.com/v26"
CALL_USD = 0.0
DEFAULT_DAYS = 7
MAX_DAYS = 730
DEFAULT_ROWS = 200
MAX_ROWS = 2000
MAX_DAILY_BUDGET = 100_000

ENDPOINTS: dict[str, list[str]] = {
    "googleads.accounts": ["/connected_accounts/{id}"],
    "googleads.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "googleads.customers": ["/tools/execute/proxy"],
    "googleads.report": ["/tools/execute/proxy"],
    "googleads.campaign": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"googleads.report": DEFAULT_ROWS}

METRICS = ("metrics.impressions", "metrics.clicks", "metrics.cost_micros", "metrics.conversions",
           "metrics.conversions_value", "metrics.ctr", "metrics.average_cpc")
LEVELS: dict[str, tuple[str, tuple[str, ...]]] = {
    "campaign": ("campaign", ("campaign.id", "campaign.name", "campaign.status",
                              "campaign.advertising_channel_type", "campaign_budget.amount_micros")),
    "ad_group": ("ad_group", ("campaign.id", "campaign.name", "ad_group.id", "ad_group.name", "ad_group.status")),
    "ad": ("ad_group_ad", ("campaign.name", "ad_group.name", "ad_group_ad.ad.id", "ad_group_ad.ad.type",
                           "ad_group_ad.status")),
    "keyword": ("keyword_view", ("campaign.name", "ad_group.name", "ad_group_criterion.criterion_id",
                                 "ad_group_criterion.keyword.text", "ad_group_criterion.keyword.match_type",
                                 "ad_group_criterion.status")),
}
SEGMENTS = ("none", "date", "device", "network")
STATUSES = ("paused", "enabled")
ID = re.compile(r"^\d{6,12}$")


def customer_id(value) -> str:
    """123-456-7890 or 1234567890 → 1234567890; anything else is refused."""
    cid = re.sub(r"[\s-]", "", str(value or ""))
    if not ID.match(cid):
        raise err("invalid_request", "customer_id must be a Google Ads customer id, e.g. 123-456-7890 (see googleads.customers).")
    return cid


def _headers(payload: dict) -> dict:
    return {"login-customer-id": payload["manager_id"]} if payload.get("manager_id") else {}


def gaql(level: str, segment: str, start: str, end: str, campaign_id: str, limit: int, active_only: bool) -> str:
    resource, names = LEVELS[level]
    fields = list(names) + ([f"segments.{segment}"] if segment != "none" else []) + list(METRICS)
    where = [f"segments.date BETWEEN '{start}' AND '{end}'"]
    if campaign_id:
        where.append(f"campaign.id = {campaign_id}")
    if active_only:
        where.append("campaign.status = 'ENABLED'")
    order = "segments.date" if segment == "date" else "metrics.cost_micros DESC"
    return f"SELECT {', '.join(fields)} FROM {resource} WHERE {' AND '.join(where)} ORDER BY {order} LIMIT {limit}"


def _get(row: dict, dotted: str):
    """A GAQL field from a REST row, where campaign.cost_micros comes back camelCase."""
    cur = row
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        camel = re.sub(r"_([a-z])", lambda m: m.group(1).upper(), part)
        cur = cur.get(camel, cur.get(part))
    return cur


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _key(field: str) -> str:
    """campaign.id → campaign_id, ad_group_ad.ad.id → ad_id, ad_group_criterion.keyword.text → keyword_text."""
    for prefix, short in (("ad_group_criterion.keyword.", "keyword_"), ("ad_group_criterion.criterion_id", "keyword_id"),
                          ("ad_group_criterion.", "keyword_"), ("ad_group_ad.ad.", "ad_"), ("ad_group_ad.", "ad_")):
        if field.startswith(prefix):
            return short + field[len(prefix):].replace(".", "_") if not prefix.endswith("_id") else short
    return field.replace(".", "_")


def report_row(r: dict, level: str, segment: str) -> dict:
    _, names = LEVELS[level]
    out = {_key(name): _get(r, name) for name in names}
    if segment != "none":
        out[segment] = _get(r, f"segments.{segment}")
    cost = _num(_get(r, "metrics.cost_micros")) / 1_000_000
    clicks, conv = _num(_get(r, "metrics.clicks")), _num(_get(r, "metrics.conversions"))
    out.update({"impressions": int(_num(_get(r, "metrics.impressions"))), "clicks": int(clicks), "cost": round(cost, 2),
                "conversions": round(conv, 2), "conversion_value": round(_num(_get(r, "metrics.conversions_value")), 2),
                "ctr": round(_num(_get(r, "metrics.ctr")), 4), "cpc": round(_num(_get(r, "metrics.average_cpc")) / 1_000_000, 2),
                "cost_per_conversion": round(cost / conv, 2) if conv else None})
    if "campaign_budget_amount_micros" in out:
        micros = out.pop("campaign_budget_amount_micros")
        out["daily_budget"] = round(_num(micros) / 1_000_000, 2) if micros is not None else None
    return out


class GoogleAdsAdapter(Connected):
    provider_slug = "googleads"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "googleads"
    APP, USE = "Google Ads", "googleads.report"
    HOLDER = "the Google account that has access to the Google Ads account"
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
            raise err("provider_not_available", f"googleads does not serve {capability}.")
        if self.is_connection(capability):
            return self.validate_connection(capability, payload)
        self._org()
        out = self.bound(payload)
        if payload.get("manager_id"):
            out["manager_id"] = customer_id(payload["manager_id"])
        if capability == "googleads.customers":
            return out
        out["customer_id"] = customer_id(payload.get("customer_id"))
        if capability == "googleads.report":
            level = str(payload.get("level") or "campaign")
            segment = str(payload.get("segment") or "none")
            if level not in LEVELS:
                raise err("invalid_request", f"level must be one of {', '.join(LEVELS)}.")
            if segment not in SEGMENTS:
                raise err("invalid_request", f"segment must be one of {', '.join(SEGMENTS)}.")
            limit = payload.get("limit", DEFAULT_ROWS)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_ROWS:
                raise err("invalid_request", f"limit must be a whole number from 1 to {MAX_ROWS}.")
            cid = payload.get("campaign_id")
            if cid not in (None, "") and not ID.match(str(cid)) and not str(cid).isdigit():
                raise err("invalid_request", "campaign_id must be a numeric campaign id.")
            start, end = googleapi.date_range(payload, default_days=DEFAULT_DAYS, max_days=MAX_DAYS, lag_days=0)
            return {**out, "level": level, "segment": segment, "limit": limit, "campaign_id": str(cid or ""),
                    "active_only": bool(payload.get("active_only")), "start_date": start, "end_date": end}
        cid = str(payload.get("campaign_id") or "").strip()
        if not cid.isdigit():
            raise err("invalid_request", "campaign_id is required: the numeric id from googleads.report.")
        status = payload.get("status")
        budget = payload.get("daily_budget")
        if status is None and budget is None:
            raise err("invalid_request", "Say what to change: status (paused or enabled) and/or daily_budget.")
        if status is not None and status not in STATUSES:
            raise err("invalid_request", "status must be paused or enabled.")
        if budget is not None:
            if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0 < budget <= MAX_DAILY_BUDGET:
                raise err("invalid_request", f"daily_budget must be a positive amount in the account's currency, at most {MAX_DAILY_BUDGET:,}.")
        return {**out, "campaign_id": cid, "status": status, "daily_budget": budget,
                "dry_run": bool(payload.get("dry_run")), "shared_budget_ok": bool(payload.get("shared_budget_ok"))}

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if self.is_connection(capability):
                code, body = self.execute_connection(capability, payload)
            else:
                row, refusal = self._active(payload)
                if refusal:
                    code, body = refusal
                elif capability == "googleads.customers":
                    code, body = self._customers(row, payload)
                elif capability == "googleads.report":
                    code, body = self._report(row, payload)
                else:
                    code, body = self._campaign(row, payload)
        except httpx.TimeoutException:
            code, body = 408, {"error": "composio timed out"}
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def _ads(self, row: dict, method: str, path: str, payload: dict, body: dict | None = None) -> tuple[int, dict]:
        meta = dict(row.get("meta") or {})
        code, out = composio.proxy(str(row["external_id"]), self._user(row["name"], meta), method, f"{API}/{path}",
                                   body=body, headers=_headers(payload))
        return code, {**out, "_name": row["name"]}

    def _search(self, row: dict, payload: dict, cid: str, query: str) -> tuple[int, dict]:
        return self._ads(row, "POST", f"customers/{cid}/googleAds:search", payload, body={"query": query})

    def _customers(self, row: dict, payload: dict) -> tuple[int, dict]:
        code, body = self._ads(row, "GET", "customers:listAccessibleCustomers", payload)
        if code != 200:
            return code, body
        names = [str(n) for n in googleapi.data(body).get("resourceNames") or []]
        found = []
        for name in names[:50]:
            cid = name.rsplit("/", 1)[-1]
            c, b = self._search(row, payload, cid, "SELECT customer.id, customer.descriptive_name, customer.currency_code, "
                                                   "customer.time_zone, customer.manager, customer.status FROM customer LIMIT 1")
            results = googleapi.data(b).get("results") if c == 200 else None
            r = results[0] if isinstance(results, list) and results else {}
            found.append({"customer_id": cid, "name": _get(r, "customer.descriptive_name") or "",
                          "currency": _get(r, "customer.currency_code") or "", "time_zone": _get(r, "customer.time_zone") or "",
                          "manager": bool(_get(r, "customer.manager")), "status": _get(r, "customer.status") or "",
                          "readable": c == 200})
        return 200, {**body, "_customers": found, "_total": len(names)}

    def _report(self, row: dict, payload: dict) -> tuple[int, dict]:
        query = gaql(payload["level"], payload["segment"], payload["start_date"], payload["end_date"],
                     payload["campaign_id"], payload["limit"], payload["active_only"])
        code, body = self._search(row, payload, payload["customer_id"], query)
        return code, {**body, "_request": {k: payload[k] for k in ("customer_id", "level", "segment", "start_date", "end_date", "limit")}}

    def _campaign(self, row: dict, payload: dict) -> tuple[int, dict]:
        cid, camp = payload["customer_id"], payload["campaign_id"]
        code, body = self._search(row, payload, cid,
                                  "SELECT campaign.id, campaign.name, campaign.status, campaign_budget.resource_name, "
                                  "campaign_budget.amount_micros, campaign_budget.explicitly_shared, customer.currency_code "
                                  f"FROM campaign WHERE campaign.id = {camp} LIMIT 1")
        if code != 200:
            return code, body
        results = googleapi.data(body).get("results")
        if not isinstance(results, list) or not results:
            return 404, {"_name": row["name"], "_layer": "provider", "data": {"error": {"message": f"no campaign {camp} in customer {cid}"}}}
        r = results[0]
        before = {"name": _get(r, "campaign.name") or "", "status": str(_get(r, "campaign.status") or "").lower(),
                  "daily_budget": round(_num(_get(r, "campaign_budget.amount_micros")) / 1_000_000, 2),
                  "currency": _get(r, "customer.currency_code") or "", "shared_budget": bool(_get(r, "campaign_budget.explicitly_shared"))}
        changes: list[str] = []
        if payload["daily_budget"] is not None:
            if before["shared_budget"] and not payload["shared_budget_ok"]:
                return 409, {"_name": row["name"], "_layer": "guard", "_before": before,
                             "error": "this campaign's budget is shared with other campaigns: changing it moves all of them. "
                                      "Send shared_budget_ok:true to change it anyway."}
            op = {"update": {"resourceName": _get(r, "campaign_budget.resource_name"),
                             "amountMicros": str(round(payload["daily_budget"] * 1_000_000 / 10_000) * 10_000)},
                  "updateMask": "amount_micros"}
            code, body = self._ads(row, "POST", f"customers/{cid}/campaignBudgets:mutate", payload,
                                   body={"operations": [op], "validateOnly": payload["dry_run"]})
            if code != 200:
                return code, {**body, "_before": before}
            changes.append("daily_budget")
        if payload["status"] is not None:
            op = {"update": {"resourceName": f"customers/{cid}/campaigns/{camp}", "status": payload["status"].upper()},
                  "updateMask": "status"}
            code, body = self._ads(row, "POST", f"customers/{cid}/campaigns:mutate", payload,
                                   body={"operations": [op], "validateOnly": payload["dry_run"]})
            if code != 200:
                return code, {**body, "_before": before, "_applied": changes}
            changes.append("status")
        after = {**before, **({"status": payload["status"]} if payload["status"] else {}),
                 **({"daily_budget": float(payload["daily_budget"])} if payload["daily_budget"] is not None else {})}
        return 200, {"_name": row["name"], "_layer": "provider", "_before": before, "_after": after, "_applied": changes,
                     "_dry_run": payload["dry_run"], "_campaign": {"customer_id": cid, "campaign_id": camp}}

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        decided = self.classify_connection(capability, response)
        if decided:
            return decided
        body, code = response.payload, response.status_code
        name = body.get("_name") or "main"
        if code == 409 and body.get("_layer") == "guard":
            return Outcome("provider_error", billable=False, detail=body.get("error") or "refused")
        if code >= 400:
            return googleapi.refused(self.APP, self.NS, name, code, body, "this Google Ads account")
        if capability == "googleads.customers":
            if body.get("_customers"):
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=False, detail="this Google account has no Google Ads account it can read")
        if capability == "googleads.report":
            rows = googleapi.data(body).get("results")
            if isinstance(rows, list) and rows:
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=False, detail="Google Ads has no data for this account, level and range")
        return Outcome("succeeded", billable=True)

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if self.is_connection(capability) or response.status_code >= 400:
            return 0, "estimated"
        return round(CALL_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if self.is_connection(capability):
            return self.normalize_connection(capability, b)
        if capability == "googleads.customers":
            found = b.get("_customers") or []
            total = b.get("_total") or len(found)
            return {"account": b.get("_name") or "", "customers": found, "count": len(found),
                    "note": f"{total - len(found)} more not read; the first 50 are here." if total > len(found) else ""}
        if capability == "googleads.report":
            asked = b.get("_request") or {}
            rows = [report_row(r, asked.get("level") or "campaign", asked.get("segment") or "none")
                    for r in googleapi.data(b).get("results") or [] if isinstance(r, dict)]
            totals = {k: round(sum(r[k] for r in rows), 2) for k in ("cost", "clicks", "impressions", "conversions", "conversion_value")}
            totals["cost_per_conversion"] = round(totals["cost"] / totals["conversions"], 2) if totals["conversions"] else None
            return {"account": b.get("_name") or "", **asked, "rows": rows, "count": len(rows), "totals": totals,
                    "note": "cost is in the account's currency; today's numbers are still settling."}
        return {"account": b.get("_name") or "", **(b.get("_campaign") or {}), "before": b.get("_before") or {},
                "after": b.get("_after") or {}, "changed": b.get("_applied") or [], "dry_run": bool(b.get("_dry_run")),
                "note": "Validated by Google, nothing applied." if b.get("_dry_run") else ""}

