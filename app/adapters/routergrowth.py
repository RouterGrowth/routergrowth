"""First-party adapter (2026-09-01): checks RouterGrowth runs itself, no
upstream provider, no credential, always live.

  email.domain_health → DNS: MX, SPF (apex or the MAIL FROM subdomain), DMARC and common DKIM selectors for a
                        sending domain, with the issues an outbound team
                        must fix before a campaign goes out.
  email.dmarc_monitor → start, check or stop collecting a domain's DMARC
                        aggregate reports (app/dmarc.py): the workspace's own
                        report address and the exact DMARC record to publish.
                        Free.
  email.dmarc_report  → the collected reports for a window: pass rate,
                        senders by IP, failing sources, policy readiness."""

import time

from ..catalog import CAPABILITIES
from ..errors import err
from ..pricing import price
from . import role_finder
from .base import Outcome, Quote, RawProviderResponse, Secret

ENDPOINTS: dict[str, list[str]] = {"email.domain_health": ["dns"], "email.dmarc_monitor": ["dns", "store"],
                                   "email.dmarc_report": ["store", "dns"],
                                   "contact.decision_maker": ["icypeas people.search", "contact.find finders"]}
VERIFIED: set[str] = {"email.domain_health", "email.dmarc_monitor", "email.dmarc_report"}
PRICING: dict[str, dict[str, int]] = {
    "email.domain_health": {"base": price(0.0), "per_result": 0},
    "email.dmarc_monitor": {"base": 0, "per_result": 0},
    "email.dmarc_report": {"base": price(0.0), "per_result": 0},
    "contact.decision_maker": {"base": role_finder.quote_micro(), "per_result": 0},
}
DMARC_ACTIONS = ("start", "status", "stop")
DMARC_DEFAULT_DAYS = 7

DKIM_SELECTORS = ("google", "selector1", "selector2", "k1", "k2", "k3", "s1", "s2", "mail", "default", "agentmail",
                  "dkim", "mandrill", "mailo", "pm", "protonmail", "zoho", "sendgrid", "smtp", "em")
MAIL_FROM_SUBDOMAINS = ("mail", "bounce", "bounces", "send", "email", "em", "mg", "return", "mta")
DNS_TIMEOUT_S = 4.0


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0].split("@")[-1]


def _resolver():
    import dns.resolver
    r = dns.resolver.Resolver()
    r.timeout = DNS_TIMEOUT_S
    r.lifetime = DNS_TIMEOUT_S * 2
    return r


def _txt(resolver, name: str) -> list[str]:
    import dns.exception
    try:
        answers = resolver.resolve(name, "TXT")
    except dns.exception.DNSException:
        return []
    out = []
    for rr in answers:
        out.append("".join(part.decode() if isinstance(part, bytes) else str(part) for part in rr.strings))
    return out


def lookup(domain: str) -> dict:
    """All DNS facts for a domain, as a plain dict (this is the 'provider response')."""
    import dns.exception
    resolver = _resolver()
    facts: dict = {"domain": domain, "mx": [], "spf": None, "dmarc": None, "dkim": {}, "a": False}
    try:
        facts["mx"] = sorted((int(rr.preference), str(rr.exchange).rstrip(".")) for rr in resolver.resolve(domain, "MX"))
    except dns.exception.DNSException:
        pass
    try:
        resolver.resolve(domain, "A")
        facts["a"] = True
    except dns.exception.DNSException:
        try:
            resolver.resolve(domain, "AAAA")
            facts["a"] = True
        except dns.exception.DNSException:
            pass
    spf = [t for t in _txt(resolver, domain) if t.lower().startswith("v=spf1")]
    facts["spf_host"] = domain
    if not spf:
        for sub in MAIL_FROM_SUBDOMAINS:
            spf = [t for t in _txt(resolver, f"{sub}.{domain}") if t.lower().startswith("v=spf1")]
            if spf:
                facts["spf_host"] = f"{sub}.{domain}"
                break
    facts["spf"] = spf[0] if spf else None
    facts["spf_count"] = len(spf)
    dmarc = [t for t in _txt(resolver, f"_dmarc.{domain}") if t.lower().startswith("v=dmarc1")]
    facts["dmarc"] = dmarc[0] if dmarc else None
    for sel in DKIM_SELECTORS:
        records = _txt(resolver, f"{sel}._domainkey.{domain}")
        if any("v=dkim1" in r.lower() or "p=" in r.lower() for r in records):
            facts["dkim"][sel] = True
    return facts


def _spf_lookups(record: str) -> int:
    """Mechanisms that count toward SPF's 10-lookup limit."""
    return sum(1 for term in record.split() if term.split(":")[0].lstrip("+-~?") in ("include", "a", "mx", "ptr", "exists", "redirect=".rstrip("=")) or term.startswith("redirect="))


def _dmarc_policy(record: str) -> str:
    for term in record.replace(" ", "").split(";"):
        if term.startswith("p="):
            return term[2:].lower()
    return ""


def assess(facts: dict) -> dict:
    issues, warnings = [], []
    if not facts["mx"]:
        issues.append("no_mx: the domain cannot receive mail, so replies and bounces are lost")
    spf = facts.get("spf")
    if not spf:
        issues.append("no_spf: publish a v=spf1 record listing your sending services")
    else:
        if facts.get("spf_count", 1) > 1:
            issues.append("multiple_spf: more than one v=spf1 record; receivers treat this as a failure")
        if "+all" in spf:
            issues.append("spf_plus_all: +all lets anyone send as you")
        elif "?all" in spf:
            warnings.append("spf_neutral: ?all gives receivers no signal; use ~all or -all")
        if _spf_lookups(spf) > 10:
            issues.append("spf_too_many_lookups: over the 10 DNS lookup limit; SPF will permerror")
    dmarc = facts.get("dmarc")
    if not dmarc:
        issues.append("no_dmarc: publish a _dmarc record; Gmail and Yahoo require it for bulk senders")
    else:
        policy = _dmarc_policy(dmarc)
        if policy == "none":
            warnings.append("dmarc_none: p=none monitors only; move to quarantine or reject once aligned")
        elif policy not in ("quarantine", "reject"):
            issues.append("dmarc_invalid_policy: p= must be none, quarantine or reject")
    if not facts.get("dkim"):
        warnings.append("no_dkim_found: no DKIM key on the common selectors; verify your provider's selector is published")
    score = max(0, 100 - 25 * len(issues) - 8 * len(warnings))
    return {"score": score, "issues": issues, "warnings": warnings}


class RouterGrowthAdapter:
    provider_slug = "routergrowth"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"routergrowth does not serve {capability}.")
        if capability == "contact.decision_maker":
            if not payload.get("company_domain") or "." not in role_finder._clean_domain(payload["company_domain"]):
                raise err("invalid_request", "company_domain must be a domain, e.g. stripe.com.",
                          {"required": ["company_domain"]})
            if role_finder._dm_role(payload) not in role_finder._DM_ROLES:
                raise err("invalid_request", f"role must be one of: {', '.join(role_finder._DM_ROLES)}.",
                          {"roles": list(role_finder._DM_ROLES)})
            return payload
        domain = _clean_domain(payload.get("domain") or "")
        if not domain or "." not in domain:
            raise err("invalid_request", "domain is required, e.g. example.com.")
        out = {**payload, "domain": domain}
        if capability in ("email.dmarc_monitor", "email.dmarc_report"):
            from .. import dmarc
            if not dmarc.enabled():
                raise err("provider_not_available", "DMARC report monitoring is not switched on on this server yet.")
            if domain == dmarc.report_domain() or domain.endswith("." + dmarc.report_domain()):
                raise err("invalid_request", "That is RouterGrowth's report domain, not one of yours.")
        if capability == "email.dmarc_monitor":
            action = str(payload.get("action") or "start").strip().lower()
            if action not in DMARC_ACTIONS:
                raise err("invalid_request", "action is start, status or stop.")
            out["action"] = action
        if capability == "email.dmarc_report":
            try:
                days = int(payload.get("days") or DMARC_DEFAULT_DAYS)
            except (TypeError, ValueError):
                raise err("invalid_request", "days is a whole number of days, 1 to 90.")
            if not 1 <= days <= 90:
                raise err("invalid_request", "days is a whole number of days, 1 to 90.")
            out["days"] = days
        if capability == "email.dmarc_report" or out.get("action") in ("status", "stop"):
            from .. import dmarc
            ctx = getattr(self, "context", None) or {}
            db = getattr(ctx.get("resources"), "db", None)
            if db is not None and ctx.get("organization_id") and dmarc.get(db, ctx["organization_id"], domain) is None:
                raise err("invalid_request", f"{domain} is not monitored by this workspace: start with "
                                             "email.dmarc_monitor (action start).")
        return out

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """The chain charges the rows the database returned plus the finder that answered."""
        if capability != "contact.decision_maker":
            return None
        return response.payload.get("_price_micro")

    def _dmarc(self, capability: str, payload: dict) -> RawProviderResponse:
        """Both DMARC capabilities work on the workspace's own monitors."""
        from .. import dmarc

        started = time.monotonic()
        ctx = getattr(self, "context", None) or {}
        db, org = getattr(ctx.get("resources"), "db", None), ctx.get("organization_id")
        if db is None or not org:
            return RawProviderResponse(500, {"error": "no workspace context"}, 0)
        domain = payload["domain"]
        if capability == "email.dmarc_monitor":
            action = payload.get("action") or "start"
            if action == "start":
                m, created = dmarc.start(db, org, domain)
            else:
                m, created = dmarc.get(db, org, domain), False
                if m is None:
                    return RawProviderResponse(404, {"error": f"{domain} is not monitored by this workspace: run with action start."},
                                               int((time.monotonic() - started) * 1000))
                if action == "stop":
                    dmarc.stop(db, m)
            dns_facts = None
            if not m.stopped:
                try:
                    dns_facts = dmarc.check(db, m)
                except Exception:
                    dns_facts = None
            return RawProviderResponse(200, dmarc.monitor_view(m, dns_facts, created), int((time.monotonic() - started) * 1000))
        m = dmarc.get(db, org, domain)
        if m is None:
            return RawProviderResponse(404, {"error": f"{domain} is not monitored by this workspace: start with email.dmarc_monitor."},
                                       int((time.monotonic() - started) * 1000))
        return RawProviderResponse(200, dmarc.summary(db, m, payload.get("days") or DMARC_DEFAULT_DAYS),
                                   int((time.monotonic() - started) * 1000))

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        if capability == "contact.decision_maker":
            return role_finder.run(payload, getattr(self, "context", None))
        if capability != "email.domain_health":
            return self._dmarc(capability, payload)
        started = time.monotonic()
        try:
            facts = lookup(_clean_domain(payload["domain"]))
        except Exception as e:
            return RawProviderResponse(502, {"error": f"dns lookup failed: {e}"[:200]},
                                       int((time.monotonic() - started) * 1000))
        return RawProviderResponse(200, facts, int((time.monotonic() - started) * 1000))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        if capability == "contact.decision_maker":
            body = response.payload
            if response.status_code == 408:
                return Outcome("provider_timeout", billable=False, detail=str(body.get("error") or "timed out"))
            if response.status_code >= 400:
                return Outcome("provider_error", billable=False, detail=str(body.get("error") or "error"))
            if body.get("email"):
                return Outcome("succeeded", billable=True)
            where, role = body.get("_asked_domain") or "this domain", body.get("_role") or "this role"
            why = (f"the lead database holds nobody senior in {role} at {where}" if not body.get("role_holders")
                   else f"no finder returned a work email for the {role} people at {where}")
            return Outcome("no_match", billable=False, detail=why)
        if capability != "email.domain_health":
            if response.status_code == 404:
                return Outcome("no_match", billable=False, detail=str(response.payload.get("error") or "not monitored"))
            if response.status_code >= 400:
                return Outcome("provider_error", billable=False, detail=str(response.payload.get("error") or "error"))
            return Outcome("succeeded", billable=capability == "email.dmarc_report" and bool(response.payload.get("reports")))
        if response.status_code >= 400:
            return Outcome("provider_error", billable=False, detail=str(response.payload.get("error") or "dns error"))
        f = response.payload
        if not f.get("mx") and not f.get("a") and not f.get("spf") and not f.get("dmarc"):
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                           detail="domain does not resolve")
        return Outcome("succeeded", billable=True)

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if capability == "contact.decision_maker":
            return int(response.payload.get("_cost_micro") or 0), "estimated"
        return 0, "measured"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        if capability == "contact.decision_maker":
            return role_finder.normalize(response.payload)
        if capability != "email.domain_health":
            return dict(response.payload)
        f = response.payload
        verdict = assess(f)
        return {
            "domain": f.get("domain"),
            "score": verdict["score"],
            "mx": [{"priority": p, "host": h} for p, h in f.get("mx", [])],
            "spf": {"present": bool(f.get("spf")), "record": f.get("spf") or "",
                    "host": (f.get("spf_host") or f.get("domain") or "") if f.get("spf") else "",
                    "lookups": _spf_lookups(f["spf"]) if f.get("spf") else 0},
            "dmarc": {"present": bool(f.get("dmarc")), "record": f.get("dmarc") or "",
                      "policy": _dmarc_policy(f["dmarc"]) if f.get("dmarc") else ""},
            "dkim": {"selectors_found": sorted(f.get("dkim", {}).keys()),
                     "selectors_checked": list(DKIM_SELECTORS)},
            "issues": verdict["issues"],
            "warnings": verdict["warnings"],
        }
