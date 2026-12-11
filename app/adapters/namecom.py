"""Live Name.com adapter (2026-09-02): domain registration for outbound.

  domain.search    → POST /v4/domains:checkAvailability   (availability + price per name)
  domain.register  → POST /v4/domains                      (purchase, registrant = the customer)
  domain.dns       → POST /v4/domains/{domain}/records     (one record per call, batched here)"""

import math
import re
import time

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import at_workspace_markup, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

PROD_BASE = "https://api.name.com/v4"
SANDBOX_BASE = "https://api.dev.name.com/v4"
TIMEOUT_S = 45
SEARCH_USD = 0.0
TYPICAL_REGISTRAR_USD = 0.0
DEFAULT_TLDS = ("com", "io", "co", "ai", "app", "dev")
MAX_CANDIDATES = 12
PREMIUM_CONSENT_USD = 500

ENDPOINTS: dict[str, list[str]] = {
    "domain.search": ["/domains:checkAvailability"],
    "domain.register": ["/domains:checkAvailability", "/domains"],
    "domain.dns": ["/domains/{domain}/records"],
}
VERIFIED: set[str] = {"domain.search"}
PRICING: dict[str, dict[str, int]] = {
    "domain.search": {"base": price(SEARCH_USD), "per_result": 0},
    "domain.register": {"base": price(TYPICAL_REGISTRAR_USD), "per_result": 0},
    "domain.dns": {"base": price(0.0), "per_result": 0},
}
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9-]+\.)+[a-z]{2,}$")
_LABEL = re.compile(r"[^a-z0-9-]+")
_RECORD_TYPES = {"A", "AAAA", "CNAME", "MX", "TXT", "NS", "SRV"}
CONTACT_FIELDS = ("first_name", "last_name", "email", "phone", "address1", "city", "zip", "country")


def _base() -> str:
    return SANDBOX_BASE if get_settings().namecom_sandbox else PROD_BASE


def _auth() -> tuple[str, str]:
    s = get_settings()
    return s.namecom_username, s.namecom_token


def _clean(value) -> str:
    d = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def candidates(p: dict) -> list[str]:
    """Full domains to check: the name as given if it has a TLD, else name × tlds."""
    name = _clean(p.get("name") or p.get("domain"))
    if _DOMAIN.match(name):
        return [name]
    label = _LABEL.sub("-", name).strip("-")
    tlds = [str(t).lstrip(".").lower() for t in (p.get("tlds") or DEFAULT_TLDS)]
    return [f"{label}.{t}" for t in tlds if t][:MAX_CANDIDATES]


def our_price_micro(registrar_usd: float) -> int:
    return price(registrar_usd)


def register_price_micro(registrar_usd: float) -> int:
    """What domain.register quotes (list) for this registrar price, all years included."""
    return max(PRICING["domain.register"]["base"], our_price_micro(registrar_usd))


def _cents_up(micro: int) -> str:
    """Dollars to the cent, rounded up: a max_cost of it covers the price."""
    return f"{math.ceil(micro / 10_000) / 100:.2f}"


def _contact(c: dict) -> dict:
    out = {"firstName": c["first_name"], "lastName": c["last_name"], "email": c["email"], "phone": c["phone"],
           "address1": c["address1"], "city": c["city"], "state": c.get("state") or "", "zip": c["zip"],
           "country": str(c["country"]).upper()}
    if c.get("company"):
        out["companyName"] = c["company"]
    return out


class NameComAdapter:
    provider_slug = "namecom"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro
        self._availability: dict[str, dict] = {}

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _resources(self):
        return (self.context or {}).get("resources")

    def _at_rate(self, list_micro: int) -> int:
        """A list price at the rate this workspace pays: what its run charges.
        Results showed the reference rate until 2026-11-09."""
        bps = (self.context or {}).get("markup_bps")
        return at_workspace_markup(list_micro, bps) if bps else list_micro

    def _shown(self, list_micro: int) -> float:
        return round(self._at_rate(list_micro) / 1_000_000, 2)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"namecom does not serve {capability}.")
        if capability == "domain.search":
            if not candidates(payload):
                raise err("invalid_request", "name is required, e.g. \"acme\" or \"acme.com\".")
            return payload
        domain = _clean(payload.get("domain"))
        if not _DOMAIN.match(domain):
            raise err("invalid_request", "domain must be a full domain name, e.g. acme.com.")
        payload = {**payload, "domain": domain}
        if capability == "domain.register":
            reg = payload.get("registrant") or {}
            missing = [f for f in CONTACT_FIELDS if not str(reg.get(f) or "").strip()]
            if missing:
                raise err("invalid_request",
                          f"registrant is missing {', '.join(missing)} (ICANN requires a full contact).")
            if "@" not in str(reg["email"]):
                raise err("invalid_request", "registrant.email must be a valid email.")
            years = int(payload.get("years") or 1)
            if years < 1 or years > 10:
                raise err("invalid_request", "years must be between 1 and 10.")
            return {**payload, "years": years}
        res = self._resources()
        if not (res and res.get("registered_domain", domain)):
            raise err("forbidden", f"{domain} was not registered through RouterGrowth by this organization.")
        records = payload.get("records") or []
        if not isinstance(records, list) or not records:
            raise err("invalid_request", "records must be a non-empty list of {type, host, answer}.")
        for r in records:
            if not isinstance(r, dict) or str(r.get("type") or "").upper() not in _RECORD_TYPES or not r.get("answer"):
                raise err("invalid_request", f"each record needs type (one of {', '.join(sorted(_RECORD_TYPES))}), host and answer.")
        return payload

    def _check(self, names: list[str]) -> dict:
        r = httpx.post(f"{_base()}/domains:checkAvailability", json={"domainNames": names}, auth=_auth(),
                       timeout=TIMEOUT_S)
        body = parse_json(r)
        if r.status_code >= 400:
            raise err("provider_error", f"namecom availability check failed: {str(body.get('message') or r.status_code)[:160]}")
        for row in body.get("results") or []:
            if isinstance(row, dict) and row.get("domainName"):
                self._availability[row["domainName"].lower()] = row
        return body

    def quote(self, capability: str, payload: dict) -> Quote:
        if capability != "domain.register":
            return Quote(price_micro=PRICING[capability]["base"])
        domain = payload["domain"]
        row = self._availability.get(domain) or (self._check([domain]) and self._availability.get(domain))
        if not row or not row.get("purchasable"):
            raise err("provider_not_available", f"{domain} is not available to register.")
        years = int(payload.get("years") or 1)
        price = float(row.get("purchasePrice") or 0) * years
        quoted = register_price_micro(price)
        if row.get("premium") and price > PREMIUM_CONSENT_USD:
            ours, cap = self._at_rate(quoted), (self.context or {}).get("max_cost_micro")
            if cap is None or cap < ours:
                need = _cents_up(ours)
                raise err("cost_limit_exceeded",
                          f"{domain} is a premium domain: ${need} for {years} year{'s' if years > 1 else ''} at this "
                          f"workspace's rate. A premium domain over ${PREMIUM_CONSENT_USD} at the registrar registers "
                          f"only with a max_cost that covers it: run again with max_cost {need} or more.",
                          {"provider": self.provider_slug, "quoted": need,
                           "max_cost": f"{cap / 1_000_000:.2f}" if cap is not None else None})
        return Quote(price_micro=quoted)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if capability == "domain.search":
                body = self._check(candidates(payload))
                return RawProviderResponse(200, body, int((time.monotonic() - started) * 1000))
            if capability == "domain.register":
                domain = payload["domain"]
                row = self._availability.get(domain) or {}
                contact = _contact(payload["registrant"])
                req = {"domain": {"domainName": domain,
                                  "contacts": {"registrant": contact, "admin": contact, "tech": contact, "billing": contact},
                                  "privacyEnabled": bool(payload.get("privacy", True)),
                                  "autorenewEnabled": bool(payload.get("auto_renew", False)), "locked": True},
                       "purchasePrice": float(row.get("purchasePrice") or 0), "years": int(payload.get("years") or 1)}
                if row.get("purchaseType"):
                    req["purchaseType"] = row["purchaseType"]
                r = httpx.post(f"{_base()}/domains", json=req, auth=_auth(), timeout=90)
                out = parse_json(r)
                res = self._resources()
                if r.status_code < 400 and (out.get("domain") or {}).get("domainName") and res:
                    d = out["domain"]
                    res.put("registered_domain", d["domainName"].lower(), str(out.get("order") or d["domainName"]),
                            {"expires": d.get("expireDate") or "", "paid": out.get("totalPaid"),
                             "registrar_price": row.get("purchasePrice"), "years": req["years"]})
                return RawProviderResponse(r.status_code, {**out, "_registrar_price": row.get("purchasePrice"),
                                                           "_years": req["years"]},
                                           int((time.monotonic() - started) * 1000))
            created, failed = [], []
            for rec in payload["records"]:
                body = {"host": str(rec.get("host") or "").strip().rstrip("."), "type": str(rec["type"]).upper(),
                        "answer": str(rec["answer"]), "ttl": int(rec.get("ttl") or 300)}
                if rec.get("priority") is not None:
                    body["priority"] = int(rec["priority"])
                r = httpx.post(f"{_base()}/domains/{payload['domain']}/records", json=body, auth=_auth(), timeout=TIMEOUT_S)
                out = parse_json(r)
                (created if r.status_code < 400 else failed).append({**body, "status": r.status_code,
                                                                     "id": out.get("id"), "error": out.get("message")})
            code = 200 if created else (failed[0]["status"] if failed else 502)
            return RawProviderResponse(code, {"created": created, "failed": failed}, int((time.monotonic() - started) * 1000))
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "namecom timed out"}, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = str(body.get("message") or body.get("details") or body.get("error") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="namecom timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="namecom rate limit")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="namecom rejected the platform credentials")
        if code == 402 or (code == 400 and "payment" in detail.lower()):
            return Outcome("provider_error", billable=False,
                           detail="the platform's name.com account balance could not cover this purchase "
                                  "(no funds or payment method on file); it needs a top-up before domain.register can run")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"namecom HTTP {code}: {detail}")
        if capability == "domain.search":
            rows = body.get("results") or []
            return Outcome("succeeded", billable=True) if rows else Outcome(
                "no_match", billable=bool(billing.get("bill_on_no_match")), detail="no results")
        if capability == "domain.register":
            ok = bool((body.get("domain") or {}).get("domainName"))
            return Outcome("succeeded", billable=True) if ok else Outcome("provider_error", billable=False,
                                                                           detail=detail or "namecom returned no domain")
        return Outcome("succeeded", billable=True) if body.get("created") else Outcome(
            "provider_error", billable=False, detail=(body.get("failed") or [{}])[0].get("error") or "no record created")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if response.status_code >= 400:
            return 0, "measured"
        if capability == "domain.register":
            paid = response.payload.get("totalPaid")
            if paid is not None:
                return round(float(paid) * 1_000_000), "measured"
            price = float(response.payload.get("_registrar_price") or 0) * int(payload.get("years") or 1)
            return round(price * 1_000_000), "estimated"
        return 0, "measured"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if capability == "domain.search":
            rows = []
            for r in b.get("results") or []:
                if not isinstance(r, dict):
                    continue
                price = float(r.get("purchasePrice") or 0)
                rows.append({"domain": r.get("domainName") or "", "available": bool(r.get("purchasable")),
                             "premium": bool(r.get("premium")),
                             "price": self._shown(register_price_micro(price)) if r.get("purchasable") else None,
                             "renewal_price": self._shown(our_price_micro(float(r.get("renewalPrice") or 0)))
                             if r.get("purchasable") else None})
            rows.sort(key=lambda x: (not x["available"], x["price"] or 0))
            return {"results": rows, "provider_items": len(rows),
                    "note": "Prices include registration through RouterGrowth for one year; register with domain.register."}
        if capability == "domain.register":
            d = b.get("domain") or {}
            years = int(b.get("_years") or d.get("years") or 1)
            return {"domain": d.get("domainName") or "", "order": b.get("order"),
                    "paid": self._shown(register_price_micro(float(b.get("_registrar_price") or 0) * years))
                    if b.get("_registrar_price") is not None else None,
                    "expires_at": d.get("expireDate") or "", "nameservers": d.get("nameservers") or [],
                    "privacy": d.get("privacyEnabled"), "auto_renew": d.get("autorenewEnabled"),
                    "next_step": "Attach it for sending with email.domain, then write the records it returns with domain.dns."}
        created = b.get("created") or []
        return {"domain": next((r.get("domainName") for r in created if r.get("domainName")), ""),
                "created": [{"id": r.get("id"), "type": r["type"], "host": r["host"], "answer": r["answer"],
                             "ttl": r["ttl"], **({"priority": r["priority"]} if r.get("priority") is not None else {})}
                            for r in created],
                "failed": [{"type": r["type"], "host": r["host"], "error": r.get("error")} for r in b.get("failed") or []],
                "provider_items": len(b.get("created") or [])}
