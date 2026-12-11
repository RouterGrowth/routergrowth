"""InboxKit adapter (2026-12-08): the customer's own InboxKit account (cold-email mailboxes and
domains on Google Workspace and Microsoft 365), connected with their own API key. The first
adapter on app/adapters/keyed.py: the key is pasted on a RouterGrowth page, sealed
(app/keyvault.py) and used here as a Bearer token against https://api.inboxkit.com. The
customer pays InboxKit; every call here is free.

  inboxkit.accounts    → every InboxKit connection the workspace holds. Free.
  inboxkit.account     → a link to the page where the key is pasted, the connection's status,
                         or its removal (which deletes the stored key).
  inboxkit.mailboxes   → POST /v1/api/mailboxes/list: the mailboxes, with status and platform.
  inboxkit.domains     → POST /v1/api/domains/list: the domains, with status and nameserver state.
  inboxkit.dns         → POST /v1/api/dns/verify: MX, SPF, DKIM and DMARC health of up to 50 domains.
  inboxkit.health      → GET /v1/api/email-insights/workspace/{overview,mailboxes-health,
                         high-bounce-mailboxes}: sends, replies and bounces, by mailbox.
  inboxkit.warmup      → GET /v1/api/warmup/stats + POST /v1/api/warmup/list: warm-up health.
  inboxkit.placement   → GET /v1/api/inbox-placement/tests[/{code}]: inbox placement results.
  inboxkit.monitoring  → POST /v1/api/infra-guard/{list,alerts}: blacklist, DNS and bounce
                         watch per domain, with the open alerts."""

import re

from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Secret, parse_json, path_id
from .connected_app import data, items, limit, text
from . import keyed
from .keyed import KeyedApp

KIND = "inboxkit_account"
CALL_USD = 0.0
DEFAULT_ROWS = 50
MAX_ROWS = 100
MAX_DNS_DOMAINS = 50

ENDPOINTS: dict[str, list[str]] = {
    "inboxkit.accounts": [],
    "inboxkit.account": ["/v1/api/account", "/v1/api/workspaces/list"],
    "inboxkit.mailboxes": ["/v1/api/mailboxes/list"],
    "inboxkit.domains": ["/v1/api/domains/list"],
    "inboxkit.dns": ["/v1/api/dns/verify"],
    "inboxkit.health": ["/v1/api/email-insights/workspace/overview", "/v1/api/email-insights/workspace/mailboxes-health",
                        "/v1/api/email-insights/workspace/high-bounce-mailboxes", "/v1/api/mailboxes/list"],
    "inboxkit.warmup": ["/v1/api/warmup/stats", "/v1/api/warmup/list"],
    "inboxkit.placement": ["/v1/api/inbox-placement/tests", "/v1/api/inbox-placement/tests/{testCode}"],
    "inboxkit.monitoring": ["/v1/api/infra-guard/list", "/v1/api/infra-guard/alerts"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"inboxkit.mailboxes": DEFAULT_ROWS, "inboxkit.domains": DEFAULT_ROWS}

READS = frozenset({("GET", "/v1/api/account"), ("GET", "/v1/api/workspaces/list"), ("POST", "/v1/api/mailboxes/list"),
                   ("POST", "/v1/api/domains/list"), ("POST", "/v1/api/dns/verify"),
                   ("GET", "/v1/api/email-insights/workspace/overview"),
                   ("GET", "/v1/api/email-insights/workspace/mailboxes-health"),
                   ("GET", "/v1/api/email-insights/workspace/high-bounce-mailboxes"),
                   ("GET", "/v1/api/warmup/stats"), ("POST", "/v1/api/warmup/list"),
                   ("GET", "/v1/api/inbox-placement/tests"), ("POST", "/v1/api/infra-guard/list"),
                   ("POST", "/v1/api/infra-guard/alerts")})
PLACEMENT_TEST = re.compile(r"^/v1/api/inbox-placement/tests/[A-Za-z0-9_-]{1,64}$")

MAILBOX_STATUS = ("active", "inactive", "scheduled", "scheduled_for_cancellation", "cancelled", "pending", "processing",
                  "waiting_for_dns_propagation", "failed", "deleted", "suspended", "archived", "renewal_failed",
                  "waiting_for_activation_email", "activation_email_received", "configuring_workspace", "configuring_dns",
                  "configuring_dkim", "configuring_auth", "finalizing_setup")
PLATFORMS = {"google": "GOOGLE", "microsoft": "MICROSOFT"}
WARMUP_STATUS = ("active", "paused", "pending_activation", "cancelled", "past_due")
HEALTH = ("healthy", "warning", "critical", "unknown")
SEVERITY = ("info", "warning", "critical")
DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def choice(payload: dict, field: str, allowed) -> str:
    value = text(payload, field, 40).lower()
    if value and value not in allowed:
        raise err("invalid_request", f"{field} must be one of: {', '.join(allowed)}.")
    return value


def page_of(payload: dict) -> int:
    return limit(payload, 1, 1000, field="page")


def cut(value, most: int = 300) -> str:
    return str(value if value is not None else "")[:most]


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class InboxKitAdapter(KeyedApp):
    provider_slug = "inboxkit"
    KIND, NS = KIND, "inboxkit"
    APP, USE, WHAT = "InboxKit", "inboxkit.mailboxes", "that workspace, domain or test"
    KEY_WHERE = "InboxKit dashboard, Settings, API & MCP tab"
    KEY_NOTE = ("An InboxKit key opens the whole InboxKit account. RouterGrowth keeps it encrypted, uses it only to read "
                "mailboxes, domains, DNS health, sending and warm-up statistics, placement tests and monitoring, and "
                "deletes it when the connection is removed. It never buys, cancels or changes anything with it.")
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    @staticmethod
    def base_url() -> str:
        return get_settings().inboxkit_base_url

    @classmethod
    def probe(cls, key: Secret) -> tuple[int, dict]:
        base, ask = cls.base_url().rstrip("/"), {"headers": {"Accept": "application/json"}, "auth": cls.auth(key)}
        r = keyed.send("GET", f"{base}/v1/api/account", **ask)
        if r.status_code != 200:
            return r.status_code, {}
        account = parse_json(r)
        meta = {"team": cut(account.get("team"), 120), "team_id": cut(account.get("uid"), 80)}
        w = keyed.send("GET", f"{base}/v1/api/workspaces/list", **ask)
        if w.status_code == 200:
            meta["workspaces"] = cls._workspaces(parse_json(w))
        return 200, meta

    @staticmethod
    def _workspaces(body: dict) -> list[dict]:
        return [{"uid": cut(w.get("uid"), 80), "name": cut(w.get("name"), 120)}
                for w in items(body.get("workspaces")) if w.get("uid")][:200]

    def unwrap(self, code: int, out: dict) -> tuple[int, dict]:
        """InboxKit can answer a refusal with a 200 and {"error": true}."""
        inner = data(out)
        if code == 200 and (inner.get("error") is True or inner.get("success") is False):
            return 400, out
        return code, out

    def call(self, row: dict, method: str, path: str, body=None, query=None, headers=None) -> tuple[int, dict]:
        if (method, path) not in READS and not (method == "GET" and PLACEMENT_TEST.match(path)):
            raise err("invalid_request", "inboxkit: not a read this adapter makes.")
        return super().call(row, method, path, body=body, query=query, headers=headers)

    def _workspace(self, row: dict, wanted: str) -> tuple[dict | None, tuple[int, dict] | None]:
        """The InboxKit workspace a call acts in: ({uid, name}, None), or (None, why not)."""
        known = items((row.get("meta") or {}).get("workspaces"))
        found = self._pick(known, wanted)
        if found is None or (not wanted and len(known) != 1):
            code, body = self.call(row, "GET", "/v1/api/workspaces/list")
            if code != 200:
                return None, (code, body)
            known = self._workspaces(data(body))
            meta = {**(row.get("meta") or {}), "workspaces": known}
            row["meta"] = meta
            self._resources().put(self.KIND, row["name"], str(row["external_id"]), meta)
            found = self._pick(known, wanted)
        names = ", ".join(sorted(w["name"] or w["uid"] for w in known)) or "none"
        if wanted and found is None:
            return None, self.guard(row, f"This InboxKit account has no workspace \"{wanted}\". It has: {names}.", code=404)
        if found is None:
            if not known:
                return None, self.guard(row, "This InboxKit account has no workspace yet: create one in InboxKit first.", code=404)
            return None, self.guard(row, f"This InboxKit account has {len(known)} workspaces ({names}): pass workspace "
                                         "with the name of the one to read.")
        return found, None

    @staticmethod
    def _pick(known: list[dict], wanted: str) -> dict | None:
        if not wanted:
            return known[0] if len(known) == 1 else None
        low = wanted.lower()
        return next((w for w in known if w["uid"].lower() == low or w["name"].lower() == low), None)

    def validate_data(self, capability: str, payload: dict) -> dict:
        out = {"workspace": text(payload, "workspace", 120)}
        if capability == "inboxkit.mailboxes":
            domain = text(payload, "domain", 253).lower()
            if domain and not DOMAIN.match(domain):
                raise err("invalid_request", "domain must be a domain name such as acme-mail.com.")
            return {**out, "domain": domain, "status": choice(payload, "status", MAILBOX_STATUS),
                    "platform": choice(payload, "platform", tuple(PLATFORMS)), "query": text(payload, "query", 120),
                    "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS), "page": page_of(payload)}
        if capability == "inboxkit.domains":
            return {**out, "query": text(payload, "query", 120), "status": text(payload, "status", 60).lower(),
                    "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS), "page": page_of(payload)}
        if capability == "inboxkit.dns":
            domains = payload.get("domains")
            if isinstance(domains, str):
                domains = [domains]
            if not isinstance(domains, list) or not domains:
                raise err("invalid_request", "domains is required: the domain names to check, up to 50.")
            if len(domains) > MAX_DNS_DOMAINS:
                raise err("invalid_request", f"domains holds {len(domains)} names; one call checks up to {MAX_DNS_DOMAINS}.")
            clean = []
            for d in domains:
                name = str(d).strip().lower() if isinstance(d, str) else ""
                if not DOMAIN.match(name):
                    raise err("invalid_request", f"domains must be domain names such as acme-mail.com; got {str(d)[:60]!r}.")
                if name not in clean:
                    clean.append(name)
            return {**out, "domains": clean}
        if capability == "inboxkit.health":
            threshold = payload.get("bounce_threshold", 7)
            if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 < threshold <= 100:
                raise err("invalid_request", "bounce_threshold is a percentage above 0 and up to 100.")
            return {**out, "period": limit(payload, 30, 90, field="period"), "bounce_threshold": threshold,
                    "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS)}
        if capability == "inboxkit.warmup":
            return {**out, "status": choice(payload, "status", WARMUP_STATUS),
                    "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS), "page": page_of(payload)}
        if capability == "inboxkit.placement":
            code = text(payload, "test_code", 64)
            return {"test_code": path_id(code, "test_code") if code else "",
                    "limit": limit(payload, 20, MAX_ROWS), "page": page_of(payload)}
        return {**out, "health": choice(payload, "health", HEALTH), "severity": choice(payload, "severity", SEVERITY),
                "limit": limit(payload, DEFAULT_ROWS, MAX_ROWS)}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        if capability == "inboxkit.placement":
            return self._placement(row, payload)
        ws, refusal = self._workspace(row, payload["workspace"])
        if refusal:
            return refusal
        head = {"X-Workspace-Id": ws["uid"]}
        code, body = getattr(self, "_" + capability.split(".", 1)[1])(row, payload, head)
        return code, ({**body, "_workspace": ws["name"] or ws["uid"]} if code == 200 else body)

    def _mailboxes(self, row: dict, p: dict, head: dict) -> tuple[int, dict]:
        ask = {"page": p["page"], "limit": p["limit"]}
        for field, key in (("query", "keyword"), ("domain", "domain"), ("status", "status")):
            if p[field]:
                ask[key] = p[field]
        if p["platform"]:
            ask["platform"] = PLATFORMS[p["platform"]]
        code, body = self.call(row, "POST", "/v1/api/mailboxes/list", body=ask, headers=head)
        if code != 200:
            return code, body
        inner = data(body)
        return 200, {"_name": row["name"], "_layer": "provider", "_rows": [self._mailbox(m) for m in items(inner.get("mailboxes"))],
                     "_total": number(inner.get("total")), "_pages": number(inner.get("pages")), "_page": p["page"]}

    @staticmethod
    def _mailbox(m: dict) -> dict:
        user, domain = cut(m.get("username"), 80), cut(m.get("domain_name"), 253)
        return {"mailbox_id": cut(m.get("uid"), 80), "email": f"{user}@{domain}" if user and domain else "",
                "first_name": cut(m.get("first_name"), 80), "last_name": cut(m.get("last_name"), 80),
                "domain": domain, "platform": cut(m.get("platform"), 20).lower(), "status": cut(m.get("status"), 40),
                "forwarding_email": cut(m.get("forwarding_email"), 254),
                "sequencer_status": cut(m.get("sequencer_status"), 40),
                "renewal_date": cut(m.get("renewal_date"), 40), "renewal_status": cut(m.get("renewal_status"), 40),
                "tags": [cut(t, 60) for t in (m.get("tags") or []) if isinstance(t, str)][:20],
                "created_at": cut(m.get("createdAt"), 40)}

    def _domains(self, row: dict, p: dict, head: dict) -> tuple[int, dict]:
        ask = {"page": p["page"], "limit": p["limit"]}
        if p["query"]:
            ask["keywords"] = p["query"]
        if p["status"]:
            ask["status"] = [p["status"]]
        code, body = self.call(row, "POST", "/v1/api/domains/list", body=ask, headers=head)
        if code != 200:
            return code, body
        inner = data(body)
        rows = [{"domain_id": cut(d.get("uid"), 80), "domain": cut(d.get("name"), 253), "status": cut(d.get("status"), 40),
                 "connection": cut(d.get("connection_type"), 20), "renewal_date": cut(d.get("renewal_date"), 40),
                 "forwarding_url": cut(d.get("forwarding_url")), "catch_all_email": cut(d.get("catch_all_email"), 254),
                 "mailboxes_assigned": cut(d.get("assigned_mailboxes"), 12),
                 "mailboxes_available": cut(d.get("available_mailboxes"), 12),
                 "nameserver_status": cut(d.get("nameserver_match_status"), 20),
                 "tags": [cut(t.get("name") if isinstance(t, dict) else t, 60) for t in (d.get("tags") or [])][:20]}
                for d in items(inner.get("domains"))]
        return 200, {"_name": row["name"], "_layer": "provider", "_rows": rows, "_total": number(inner.get("total")),
                     "_pages": number(inner.get("pages")), "_page": p["page"],
                     "_counts": {k: v for k, v in (inner.get("status_counts") or {}).items() if number(v) is not None},
                     "_ns": {k: v for k, v in (inner.get("nameserver_status_counts") or {}).items() if number(v) is not None}}

    def _dns(self, row: dict, p: dict, head: dict) -> tuple[int, dict]:
        code, body = self.call(row, "POST", "/v1/api/dns/verify", body={"domains": p["domains"]}, headers=head)
        if code != 200:
            return code, body
        inner = data(body)
        rows = []
        for r in items(inner.get("results")):
            records = [{"record": cut(x.get("label"), 60), "type": cut(x.get("type"), 12), "host": cut(x.get("host"), 253),
                        "status": cut(x.get("status"), 20), "issue": cut(x.get("issue")),
                        **({"current_value": cut(x.get("current_value")), "expected_value": cut(x.get("expected_value"))}
                           if x.get("status") not in ("ok", "not_applicable") else {})}
                       for x in items(r.get("records"))]
            rows.append({"domain": cut(r.get("domain"), 253), "health": cut(r.get("overall_health") or "unknown", 20),
                         "needs_repair": bool(r.get("needs_repair")), "platform": cut(r.get("platform"), 20).lower(),
                         "message": cut(r.get("error_message") or r.get("message")), "records": records})
        summary = {k: v for k, v in (inner.get("summary") or {}).items() if number(v) is not None}
        return 200, {"_name": row["name"], "_layer": "provider", "_rows": rows, "_summary": summary}

    def _emails(self, row: dict, head: dict, ids: list[str]) -> dict[str, str]:
        """mailbox_id → address, for statistics that name a mailbox by id only. A courtesy
        read: when it fails the rows keep their ids."""
        ids = [i for i in dict.fromkeys(ids) if i][:MAX_ROWS]
        if not ids:
            return {}
        code, body = self.call(row, "POST", "/v1/api/mailboxes/list", body={"page": 1, "limit": len(ids), "uids": ids},
                               headers=head)
        if code != 200:
            return {}
        return {m["mailbox_id"]: m["email"] for m in map(self._mailbox, items(data(body).get("mailboxes"))) if m["email"]}

    def _health(self, row: dict, p: dict, head: dict) -> tuple[int, dict]:
        base = "/v1/api/email-insights/workspace"
        code, body = self.call(row, "GET", f"{base}/overview", query={"period": p["period"]}, headers=head)
        if code != 200:
            return code, body
        o = data(body).get("data") or {}
        overview = {k: number(o.get(src)) for k, src in (
            ("sent", "sent"), ("received", "received"), ("replies", "reply"), ("auto_replies", "auto_reply"),
            ("hard_bounces", "bounce_hard"), ("soft_bounces", "bounce_soft"), ("active_mailboxes", "active_mailboxes"),
            ("bounce_rate", "bounce_rate"), ("reply_rate", "reply_rate"))}
        code, body = self.call(row, "GET", f"{base}/mailboxes-health", query={"page": 1, "limit": p["limit"]}, headers=head)
        if code != 200:
            return code, body
        week = [{"mailbox_id": cut(m.get("mailbox_id"), 80), "status": cut(m.get("status"), 20),
                 "sent_7d": number(m.get("sent_non_warmup_7d")), "replies_7d": number(m.get("reply_7d")),
                 "bounces_7d": number(m.get("bounce_7d")), "reply_rate_percent": number(m.get("attributed_reply_rate_percent")),
                 "bounce_rate_percent": number(m.get("bounce_rate_percent")), "last_event_at": cut(m.get("last_event_at"), 40)}
                for m in items(data(body).get("data"))]
        code, body = self.call(row, "GET", f"{base}/high-bounce-mailboxes",
                               query={"threshold": p["bounce_threshold"], "limit": p["limit"]}, headers=head)
        if code != 200:
            return code, body
        high = [{"mailbox_id": cut(m.get("mailbox_id"), 80), "bounce_rate": number(m.get("bounce_rate")),
                 "sent": number(m.get("total_sent")), "bounces": number(m.get("total_bounces"))}
                for m in items((data(body).get("data") or {}).get("mailboxes"))]
        emails = self._emails(row, head, [m["mailbox_id"] for m in high + week])
        for m in high + week:
            m["email"] = emails.get(m["mailbox_id"], "")
        return 200, {"_name": row["name"], "_layer": "provider", "_overview": overview, "_week": week, "_high": high,
                     "_period": p["period"], "_threshold": p["bounce_threshold"]}

    def _warmup(self, row: dict, p: dict, head: dict) -> tuple[int, dict]:
        code, body = self.call(row, "GET", "/v1/api/warmup/stats", headers=head)
        if code != 200:
            return code, body
        s = data(body).get("stats") or {}
        stats = {k: number(s.get(src)) for k, src in (
            ("subscriptions", "totalCount"), ("active", "activeCount"), ("pending", "pendingCount"), ("paused", "pausedCount"),
            ("past_due", "pastDueCount"), ("excellent", "excellentHealthCount"), ("good", "goodHealthCount"),
            ("warning", "warningHealthCount"), ("critical", "criticalHealthCount"), ("emails_sent", "totalEmailsSent"),
            ("emails_received", "totalEmailsReceived"), ("average_health_score", "avgHealthScore"))}
        ask = {"page": p["page"], "limit": p["limit"], **({"status": p["status"]} if p["status"] else {})}
        code, body = self.call(row, "POST", "/v1/api/warmup/list", body=ask, headers=head)
        if code != 200:
            return code, body
        inner = data(body)
        rows = []
        for w in items(inner.get("subscriptions")):
            c = w.get("cached_stats") if isinstance(w.get("cached_stats"), dict) else {}
            rows.append({"email": cut(w.get("mailbox_email"), 254), "status": cut(w.get("status"), 30),
                         "health": cut(w.get("health_status"), 20), "health_score": number(c.get("health_score")),
                         "inbox_rate": number(c.get("inbox_rate")), "warmup_day": number(c.get("warmup_day")),
                         "daily_volume": number(c.get("current_volume")), "target_volume": number(c.get("target_volume")),
                         "emails_sent": number(c.get("emails_sent")), "emails_received": number(c.get("emails_received")),
                         "started_at": cut(w.get("started_at"), 40)})
        return 200, {"_name": row["name"], "_layer": "provider", "_stats": stats, "_rows": rows,
                     "_total": number(inner.get("total")), "_pages": number(inner.get("pages")), "_page": p["page"]}

    @staticmethod
    def _test(t: dict) -> dict:
        s = t.get("summary") if isinstance(t.get("summary"), dict) else {}
        return {"test_code": cut(t.get("test_code"), 64), "name": cut(t.get("test_name"), 200), "status": cut(t.get("status"), 20),
                "score": number(s.get("overallScore")), "inbox": number(s.get("totalPrimary")), "spam": number(s.get("totalSpam")),
                "promotions": number(s.get("totalPromotions")), "other": number(s.get("totalOther")),
                "not_found": number(s.get("totalNotFound")),
                "senders": [cut(m.get("email"), 254) for m in items(t.get("sender_mailboxes"))][:50],
                "created_at": cut(t.get("created_at"), 40), "completed_at": cut(t.get("completed_at"), 40)}

    def _placement(self, row: dict, p: dict) -> tuple[int, dict]:
        if not p["test_code"]:
            code, body = self.call(row, "GET", "/v1/api/inbox-placement/tests", query={"page": p["page"], "limit": p["limit"]})
            if code != 200:
                return code, body
            inner = data(body)
            return 200, {"_name": row["name"], "_layer": "provider", "_rows": [self._test(t) for t in items(inner.get("tests"))],
                         "_total": number((inner.get("pagination") or {}).get("total")), "_page": p["page"]}
        code, body = self.call(row, "GET", f"/v1/api/inbox-placement/tests/{p['test_code']}")
        if code != 200:
            return code, body
        t = data(body).get("test") if isinstance(data(body).get("test"), dict) else {}
        placements = [{"receiver": cut(r.get("receiverEmail"), 254), "receiver_type": cut(r.get("receiverType"), 30),
                       "sender": cut(s.get("senderEmail"), 254), "placement": cut(s.get("placement"), 20)}
                      for r in items(t.get("results")) for s in items(r.get("senders"))][:500]
        return 200, {"_name": row["name"], "_layer": "provider", "_test": self._test(t), "_placements": placements}

    def _monitoring(self, row: dict, p: dict, head: dict) -> tuple[int, dict]:
        ask = {"page": 1, "limit": p["limit"], **({"health": p["health"]} if p["health"] else {})}
        code, body = self.call(row, "POST", "/v1/api/infra-guard/list", body=ask, headers=head)
        if code != 200:
            return code, body
        domains = [{"domain": cut(d.get("domain_name"), 253), "status": cut(d.get("status"), 30),
                    "blacklist": cut(d.get("blacklist_status"), 20), "dns": cut(d.get("dns_watchdog_status"), 20),
                    "bounces": cut(d.get("bounce_status"), 20), "health_score": number(d.get("health_score")),
                    "bounce_rate": number(d.get("bounce_rate")), "bounce_trend": cut(d.get("bounce_trend"), 20),
                    "last_blacklist_check": cut(d.get("last_blacklist_check"), 40)}
                   for d in items(data(body).get("subscriptions"))]
        ask = {"page": 1, "limit": p["limit"], "status": "active", **({"severity": p["severity"]} if p["severity"] else {})}
        code, body = self.call(row, "POST", "/v1/api/infra-guard/alerts", body=ask, headers=head)
        if code != 200:
            return code, body
        alerts = [{"domain": cut(a.get("domain_name"), 253), "type": cut(a.get("alert_type"), 40),
                   "severity": cut(a.get("severity"), 20), "title": cut(a.get("title"), 200), "message": cut(a.get("message"), 500),
                   "status": cut(a.get("status"), 20), "created_at": cut(a.get("created_at"), 40)}
                  for a in items(data(body).get("alerts"))]
        return 200, {"_name": row["name"], "_layer": "provider", "_domains": domains, "_alerts": alerts}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == "inboxkit.placement" and "_test" in body:
            return Outcome("succeeded", billable=True)
        if capability == "inboxkit.health":
            return Outcome("succeeded", billable=True)
        if capability == "inboxkit.monitoring":
            return Outcome("succeeded", billable=True) if body.get("_domains") or body.get("_alerts") else \
                Outcome("no_match", billable=False, detail="no domain is under InfraGuard monitoring in this workspace")
        if not body.get("_rows"):
            return Outcome("no_match", billable=False, detail="nothing matched")
        return Outcome("succeeded", billable=True)

    def normalize_data(self, capability: str, b: dict) -> dict:
        head = {"account": b.get("_name") or "", "workspace": b.get("_workspace") or ""}
        rows = b.get("_rows") or []
        paging = {"count": len(rows), "total": b.get("_total"), "page": b.get("_page"), "pages": b.get("_pages")}
        if capability == "inboxkit.mailboxes":
            return {**head, "mailboxes": rows, **paging}
        if capability == "inboxkit.domains":
            return {**head, "domains": rows, **paging, "status_counts": b.get("_counts") or {},
                    "nameserver_status_counts": b.get("_ns") or {}}
        if capability == "inboxkit.dns":
            return {**head, "domains": rows, "count": len(rows), "summary": b.get("_summary") or {},
                    "note": "Read only: nothing was repaired. Fix the records at the DNS host, or run Repair in InboxKit."}
        if capability == "inboxkit.health":
            return {**head, "period_days": b.get("_period"), "overview": b.get("_overview") or {},
                    "mailboxes": b.get("_week") or [], "high_bounce": b.get("_high") or [],
                    "bounce_threshold_percent": b.get("_threshold"),
                    "note": "mailboxes covers the last 7 days and leaves out mailboxes with no activity; high_bounce "
                            "covers the last 30 days. Warm-up traffic is not counted as sent."}
        if capability == "inboxkit.warmup":
            return {**head, "stats": b.get("_stats") or {}, "mailboxes": rows, **paging}
        if capability == "inboxkit.placement":
            if "_test" in b:
                return {"account": head["account"], "test": b["_test"], "placements": b.get("_placements") or []}
            return {"account": head["account"], "tests": rows, "count": len(rows), "total": b.get("_total"), "page": b.get("_page")}
        return {**head, "domains": b.get("_domains") or [], "alerts": b.get("_alerts") or [],
                "count": len(b.get("_domains") or [])}
