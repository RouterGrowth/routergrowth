"""LinkedIn Ads adapter (2026-12-03): run the customer's own LinkedIn ad accounts from the agent,
through Composio (toolkit `linkedin_ads`). Composio keeps and refreshes the token and forwards
RouterGrowth's request to LinkedIn's Marketing API (app/adapters/composio.py, lifecycle in
app/adapters/connected.py, dispatch in app/adapters/connected_app.py). Separate from the
`linkedin.*` capabilities, which run a member's own LinkedIn through Unipile.

  linkedinads.accounts    → every LinkedIn Ads connection the workspace holds. Free.
  linkedinads.account     → a Connect Link for a named connection, its status, or its removal.
  linkedinads.ad_accounts → GET /rest/adAccounts?q=search and /rest/adAccountUsers?q=authenticatedUser:
                            the ad accounts the member can open, with currency, status and their role.
  linkedinads.report      → GET /rest/adAnalytics?q=analytics, pivoted by account, campaign group,
                            campaign or creative, over a range of days (optionally by day):
                            impressions, clicks, cost, conversions, leads, CTR, CPC, cost per
                            conversion and per lead, with campaign and group names joined in.
  linkedinads.campaign    → POST /rest/adAccounts/{a}/adCampaigns/{c} (X-RestLi-Method: PARTIAL_UPDATE):
                            pause or activate one campaign, or set its daily budget. With dry_run
                            it reads the campaign and says what would change, applying nothing
                            (LinkedIn has no validate-only mode)."""

import re
from datetime import date
from urllib.parse import quote

from ..errors import err
from ..pricing import price
from . import composio, googleapi
from .base import Outcome
from .connected_app import ConnectedApp, data, items, limit

KIND = "linkedinads_account"
TOOLKIT = "linkedin_ads"
API = "https://api.linkedin.com/rest"
USERINFO = "https://api.linkedin.com/v2/userinfo"
VERSION = "202611"
HEADERS = {"LinkedIn-Version": VERSION, "X-Restli-Protocol-Version": "2.0.0"}
CALL_USD = 0.0
DEFAULT_DAYS = 30
MAX_DAYS = 730
DEFAULT_ROWS = 200
MAX_ROWS = 2000
MAX_DAILY_BUDGET = 100_000

ENDPOINTS: dict[str, list[str]] = {
    "linkedinads.accounts": ["/connected_accounts/{id}"],
    "linkedinads.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "linkedinads.ad_accounts": ["/tools/execute/proxy"],
    "linkedinads.report": ["/tools/execute/proxy"],
    "linkedinads.campaign": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"linkedinads.report": DEFAULT_ROWS}

LEVELS = {"account": ("ACCOUNT", "sponsoredAccount"), "campaign_group": ("CAMPAIGN_GROUP", "sponsoredCampaignGroup"),
          "campaign": ("CAMPAIGN", "sponsoredCampaign"), "creative": ("CREATIVE", "sponsoredCreative")}
SEGMENTS = {"none": "ALL", "date": "DAILY"}
METRICS = ("impressions", "clicks", "landingPageClicks", "costInLocalCurrency", "externalWebsiteConversions",
           "oneClickLeads", "totalEngagements")
STATUSES = ("paused", "active")
ID = re.compile(r"^\d{1,20}$")


def numeric_id(value, field: str, kind: str) -> str:
    """123 or urn:li:<kind>:123 → 123; anything else is refused."""
    raw = str(value or "").strip()
    if raw.startswith(f"urn:li:{kind}:"):
        raw = raw.rsplit(":", 1)[-1]
    if not ID.match(raw):
        raise err("invalid_request", f"{field} must be a numeric LinkedIn id (or its urn:li:{kind} URN).")
    return raw


def urn_list(kind: str, ids: list[str]) -> str:
    return "List(" + ",".join(quote(f"urn:li:{kind}:{i}", safe="") for i in ids) + ")"


def rest_date(day: str) -> str:
    d = date.fromisoformat(day)
    return f"(year:{d.year},month:{d.month},day:{d.day})"


def analytics_url(account: str, level: str, segment: str, start: str, end: str, campaign: str) -> str:
    pivot, _ = LEVELS[level]
    url = (f"{API}/adAnalytics?q=analytics&pivot={pivot}&timeGranularity={SEGMENTS[segment]}"
           f"&dateRange=(start:{rest_date(start)},end:{rest_date(end)})"
           f"&accounts={urn_list('sponsoredAccount', [account])}&fields={','.join(('pivotValues', 'dateRange') + METRICS)}")
    if campaign:
        url += f"&campaigns={urn_list('sponsoredCampaign', [campaign])}"
    return url


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _day(value) -> str:
    try:
        return date(int(value["year"]), int(value["month"]), int(value["day"])).isoformat()
    except (TypeError, KeyError, ValueError):
        return ""


def money(value) -> float | None:
    return round(_num(value.get("amount")), 2) if isinstance(value, dict) and value.get("amount") is not None else None


def report_row(element: dict, level: str, segment: str, names: dict[str, dict]) -> dict:
    urn = str((element.get("pivotValues") or [""])[0] or "")
    rid = urn.rsplit(":", 1)[-1]
    out: dict = {f"{level}_id": rid}
    if level in ("campaign", "campaign_group"):
        known = names.get(rid) or {}
        out.update({f"{level}_name": known.get("name") or "", "status": str(known.get("status") or "").lower()})
        if level == "campaign":
            out["daily_budget"] = money(known.get("dailyBudget"))
    if segment == "date":
        out["date"] = _day((element.get("dateRange") or {}).get("start"))
    cost, clicks = _num(element.get("costInLocalCurrency")), _num(element.get("clicks"))
    impressions, conv, leads = _num(element.get("impressions")), _num(element.get("externalWebsiteConversions")), _num(element.get("oneClickLeads"))
    out.update({"impressions": int(impressions), "clicks": int(clicks), "landing_page_clicks": int(_num(element.get("landingPageClicks"))),
                "engagements": int(_num(element.get("totalEngagements"))), "cost": round(cost, 2),
                "conversions": int(conv), "leads": int(leads),
                "ctr": round(clicks / impressions, 4) if impressions else 0.0, "cpc": round(cost / clicks, 2) if clicks else None,
                "cost_per_conversion": round(cost / conv, 2) if conv else None,
                "cost_per_lead": round(cost / leads, 2) if leads else None})
    return out


class LinkedInAdsAdapter(ConnectedApp):
    provider_slug = "linkedinads"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "linkedinads"
    APP, USE, WHAT = "LinkedIn Ads", "linkedinads.ad_accounts", "that ad account or campaign"
    HOLDER = "the LinkedIn member with a role on the ad account (Campaign Manager or Account Manager to change campaigns)"
    IDENTITY = ("user",)
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    def detail(self, body: dict) -> str:
        inner = data(body)
        message = str(inner.get("message") or "").strip()
        code = str(inner.get("code") or inner.get("serviceErrorCode") or "").strip()
        return (f"{message} ({code})" if message and code else message or code or super().detail(body))[:500]

    def _identify(self, connected_account_id: str, user: str) -> dict:
        code, body = composio.proxy(connected_account_id, user, "GET", USERINFO)
        inner = data(body) if code == 200 else {}
        who = str(inner.get("email") or inner.get("name") or "").strip()
        return {"user": who[:200]} if who else {}

    def _get(self, row: dict, url: str) -> tuple[int, dict]:
        return self.call(row, "GET", url, headers=HEADERS)

    def validate_data(self, capability: str, payload: dict) -> dict:
        if capability == "linkedinads.ad_accounts":
            return {"include_test": bool(payload.get("include_test"))}
        account = numeric_id(payload.get("ad_account_id"), "ad_account_id", "sponsoredAccount")
        if capability == "linkedinads.report":
            level, segment = str(payload.get("level") or "campaign"), str(payload.get("segment") or "none")
            if level not in LEVELS:
                raise err("invalid_request", f"level must be one of {', '.join(LEVELS)}.")
            if segment not in SEGMENTS:
                raise err("invalid_request", "segment must be none or date.")
            campaign = payload.get("campaign_id")
            campaign = numeric_id(campaign, "campaign_id", "sponsoredCampaign") if campaign not in (None, "") else ""
            start, end = googleapi.date_range(payload, default_days=DEFAULT_DAYS, max_days=MAX_DAYS, lag_days=0)
            return {"ad_account_id": account, "level": level, "segment": segment, "campaign_id": campaign,
                    "start_date": start, "end_date": end, "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS)}
        campaign = numeric_id(payload.get("campaign_id"), "campaign_id", "sponsoredCampaign")
        status, budget = payload.get("status"), payload.get("daily_budget")
        if status is None and budget is None:
            raise err("invalid_request", "Say what to change: status (paused or active) and/or daily_budget.")
        if status is not None and status not in STATUSES:
            raise err("invalid_request", "status must be paused or active.")
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0 < budget <= MAX_DAILY_BUDGET):
            raise err("invalid_request", f"daily_budget must be a positive amount in the account's currency, at most {MAX_DAILY_BUDGET:,}.")
        return {"ad_account_id": account, "campaign_id": campaign, "status": status, "daily_budget": budget,
                "dry_run": bool(payload.get("dry_run"))}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        if capability == "linkedinads.ad_accounts":
            return self._ad_accounts(row, payload)
        if capability == "linkedinads.report":
            return self._report(row, payload)
        return self._campaign(row, payload)

    def _ad_accounts(self, row: dict, payload: dict) -> tuple[int, dict]:
        code, body = self._get(row, f"{API}/adAccounts?q=search&pageSize=100")
        if code != 200:
            return code, body
        c, b = self._get(row, f"{API}/adAccountUsers?q=authenticatedUser")
        roles = {str(u.get("account") or "").rsplit(":", 1)[-1]: str(u.get("role") or "") for u in items(data(b).get("elements"))} if c == 200 else {}
        found = [{"ad_account_id": str(a.get("id") or ""), "name": a.get("name") or "", "currency": a.get("currency") or "",
                  "status": str(a.get("status") or "").lower(), "type": str(a.get("type") or "").lower(), "test": bool(a.get("test")),
                  "role": roles.get(str(a.get("id") or ""), "").lower()}
                 for a in items(data(body).get("elements"))]
        if not payload["include_test"]:
            found = [a for a in found if not a["test"]]
        return 200, {**body, "_ad_accounts": found}

    def _names(self, row: dict, account: str, level: str) -> dict[str, dict]:
        """Campaign or campaign group names by id, for the report; empty when the listing is refused."""
        path = {"campaign": "adCampaigns", "campaign_group": "adCampaignGroups"}.get(level)
        if not path:
            return {}
        out: dict[str, dict] = {}
        token = ""
        for _ in range(10):
            code, body = self._get(row, f"{API}/adAccounts/{account}/{path}?q=search&pageSize=1000" + (f"&pageToken={quote(token)}" if token else ""))
            if code != 200:
                break
            inner = data(body)
            out.update({str(e.get("id")): e for e in items(inner.get("elements")) if e.get("id") is not None})
            token = str((inner.get("metadata") or {}).get("nextPageToken") or "")
            if not token:
                break
        return out

    def _report(self, row: dict, payload: dict) -> tuple[int, dict]:
        code, body = self._get(row, analytics_url(payload["ad_account_id"], payload["level"], payload["segment"],
                                                  payload["start_date"], payload["end_date"], payload["campaign_id"]))
        if code != 200:
            return code, body
        names = self._names(row, payload["ad_account_id"], payload["level"]) if items(data(body).get("elements")) else {}
        asked = {k: payload[k] for k in ("ad_account_id", "level", "segment", "campaign_id", "start_date", "end_date", "limit")}
        return 200, {**body, "_names": names, "_request": asked}

    def _campaign(self, row: dict, payload: dict) -> tuple[int, dict]:
        account, campaign = payload["ad_account_id"], payload["campaign_id"]
        url = f"{API}/adAccounts/{account}/adCampaigns/{campaign}"
        code, body = self._get(row, url)
        if code != 200:
            return code, body
        c = data(body)
        budget = c.get("dailyBudget") if isinstance(c.get("dailyBudget"), dict) else {}
        before = {"name": c.get("name") or "", "status": str(c.get("status") or "").lower(),
                  "daily_budget": money(budget), "currency": budget.get("currencyCode") or ""}
        if before["status"] not in ("active", "paused"):
            return self.guard(row, f"campaign {campaign} is {before['status'] or 'in an unknown state'}: only an active or "
                                   "paused campaign can be changed here.", _before=before)
        patch: dict = {}
        if payload["status"] is not None:
            patch["status"] = payload["status"].upper()
        if payload["daily_budget"] is not None:
            if not before["currency"]:
                return self.guard(row, f"campaign {campaign} has no daily budget to change (it may run on a total budget only).",
                                  _before=before)
            patch["dailyBudget"] = {"amount": f"{payload['daily_budget']:.2f}", "currencyCode": before["currency"]}
        after = {**before, **({"status": payload["status"]} if payload["status"] else {}),
                 **({"daily_budget": round(float(payload["daily_budget"]), 2)} if payload["daily_budget"] is not None else {})}
        changed = [k for k in ("status", "daily_budget") if before.get(k) != after.get(k)]
        if payload["dry_run"] or not changed:
            return 200, {"_name": row["name"], "_layer": "provider", "_before": before, "_after": after, "_applied": [],
                         "_would": changed, "_dry_run": payload["dry_run"], "_campaign": {"ad_account_id": account, "campaign_id": campaign}}
        code, out = self.call(row, "POST", url, body={"patch": {"$set": patch}},
                              headers={**HEADERS, "X-RestLi-Method": "PARTIAL_UPDATE"})
        if code not in (200, 204):
            return code, {**out, "_before": before}
        return 200, {"_name": row["name"], "_layer": "provider", "_before": before, "_after": after, "_applied": changed,
                     "_dry_run": False, "_campaign": {"ad_account_id": account, "campaign_id": campaign}}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == "linkedinads.ad_accounts" and not body.get("_ad_accounts"):
            return Outcome("no_match", billable=False, detail="this LinkedIn member has no ad account it can open")
        if capability == "linkedinads.report" and not items(data(body).get("elements")):
            return Outcome("no_match", billable=False, detail="LinkedIn has no ad data for this account, level and range")
        return Outcome("succeeded", billable=True)

    def normalize_data(self, capability: str, b: dict) -> dict:
        account = b.get("_name") or ""
        if capability == "linkedinads.ad_accounts":
            found = b.get("_ad_accounts") or []
            return {"account": account, "ad_accounts": found, "count": len(found)}
        if capability == "linkedinads.report":
            asked = b.get("_request") or {}
            level, segment = asked.get("level") or "campaign", asked.get("segment") or "none"
            rows = [report_row(e, level, segment, b.get("_names") or {}) for e in items(data(b).get("elements"))]
            rows.sort(key=lambda r: (r.get("date") or "", -r["cost"]) if segment == "date" else (-r["cost"],))
            rows = rows[:asked.get("limit") or DEFAULT_ROWS]
            totals = {k: round(sum(r[k] for r in rows), 2) for k in ("cost", "impressions", "clicks", "conversions", "leads")}
            totals["cost_per_conversion"] = round(totals["cost"] / totals["conversions"], 2) if totals["conversions"] else None
            totals["cost_per_lead"] = round(totals["cost"] / totals["leads"], 2) if totals["leads"] else None
            return {"account": account, **asked, "rows": rows, "count": len(rows), "totals": totals,
                    "note": "cost is in the ad account's currency; the last two days are still settling."}
        would = b.get("_would") or []
        note = ("Nothing applied: dry_run. Send it again without dry_run to make the change." if b.get("_dry_run")
                else "Nothing to change: the campaign is already like that." if not b.get("_applied") else "")
        return {"account": account, **(b.get("_campaign") or {}), "before": b.get("_before") or {},
                "after": b.get("_after") or {}, "changed": b.get("_applied") or [], "would_change": would,
                "dry_run": bool(b.get("_dry_run")), "note": note}
