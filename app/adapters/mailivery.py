"""Live Mailivery adapter (2026-09-28): warm-up, inbox placement tests and blacklist monitors.

  email.warmup         → start, retune, pause, resume or stop warm-up on one of
                         the workspace's inboxes, or connect a mailbox hosted elsewhere:
                           start (new)    GET  /account/limits (pool headroom),
                                          AgentMail POST /v0/inboxes/{inbox_id}/api-keys,
                                          POST /campaigns/smtp, PATCH /campaigns/{id}/start-warmup
                           connect        GET  /embed/form/secure?tags=rg-<org8>,rgc-<nonce>: a
                                          one-time link to Mailivery's hosted form, where the owner
                                          of a Google Workspace, Microsoft 365 or other SMTP mailbox
                                          signs it in
                           start (connected) GET /campaigns?tags=rgc-<nonce> finds what the form
                                          created, then .../update-email-per-day, .../update-response-rate,
                                          .../enable-ramp-up, .../update-sending-schedule and
                                          .../start-warmup (.../resume-warmup when it is held paused)
                           start (again)  PATCH .../update-email-per-day, .../enable-ramp-up,
                                          .../update-sending-schedule (and resume when paused)
                           pause          PATCH .../pause-warmup
                           resume         PATCH .../resume-warmup, reconnecting with a fresh
                                          inbox key when Mailivery says the credentials failed
                           stop           DELETE /campaigns/{id}, then AgentMail revokes the key
  email.warmup_status  → GET /campaigns?tags=rg-<org8> for all of the workspace's
                         warm-ups, or for one inbox GET /campaigns/{id} with its
                         ramp-up, PATCH .../get-health-score and PATCH .../get-metrics.
                         Lists connected mailboxes not warming yet too. Free.
  email.placement_test → POST /inbox-placement-tests/copy-paste (a seed list the
                         workspace sends to from any tool) or .../connected-mailbox (a
                         warmed inbox sends the test itself), then POST .../{id}/schedule
                         to repeat it (GET .../wallet first); unschedule sends the
                         schedule back disabled
  email.placement_results → GET /inbox-placement-tests/{id}, and .../{id}/results once it
                         completed; without test_id GET /inbox-placement-tests?search=rg-<org8>. Free.
  email.blacklist_monitor → POST /blacklists (add), DELETE /blacklists/{id} (remove)
  email.blacklist_status → GET /blacklists, and GET /blacklists/{id} for one monitor's checks. Free."""

import html
import ipaddress
import math
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import price
from .agentmail import API_BASE as AGENTMAIL_BASE
from .agentmail import EMAIL_USD as AGENTMAIL_EMAIL_USD
from .agentmail import SHARED_DOMAIN, org_prefix
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json, path_id

API_BASE = "https://app.mailivery.io/api/v1"
TIMEOUT_S = 45

PLAN_USD = 0.0
PLAN_POOL = 800
SLOT_USD = PLAN_USD / PLAN_POOL
RESPONSE_RATE = 30
REPLIES = 1 + RESPONSE_RATE / 100
RENEWAL_DAYS = 30
SEND_DAYS = 22
DEFAULT_PER_DAY = 20
MAX_PER_DAY = 50
SCHEDULE = "Weekdays - 8am to 6pm"
DEFAULT_TIMEZONE = "America/New_York"
SPEEDS = ("slow", "normal", "fast")
ACTIONS = ("start", "pause", "resume", "stop", "connect")
LINK_TTL_S = 900
CONNECT_KEEP = timedelta(days=1)
CLOCK_SKEW = timedelta(minutes=5)

IPT_CREDIT_USD = 0.0
IPT_SEEDS = 20
SCHEDULE_RUNS = {"daily": 30.0, "weekly": 30 / 7, "bi_weekly": 30 / 14, "monthly": 1.0}
METHODS = ("seed_list", "inbox")
PROVIDER_FILTERS = ("all", "business", "consumer")
TEST_RUNNING = ("pending", "sending", "detecting", "analyzing", "scheduled")

MONITOR_USD = 0.0

FREE = {"charge_micro": 0, "cost_micro": 0, "new_period": False}

KEY_NAME = "mailivery-warmup"
KEY_PERMISSIONS = {p: True for p in ("inbox_read", "message_read", "message_update", "message_send",
                                     "label_spam_read", "label_trash_read", "label_blocked_read",
                                     "label_unauthenticated_read")}
SMTP_HOST, SMTP_PORT = "smtp.agentmail.to", 465
IMAP_HOST, IMAP_PORT = "imap.agentmail.to", 993

_EMAIL = re.compile(r"^[^@\s]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,63}$")
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$")


def monthly_cost_usd(per_day: int, hosted: bool = True) -> float:
    """What one warm-up costs the platform per period: its share of the
    Mailivery pool plus, for an inbox AgentMail hosts, the AgentMail sends it
    makes (the warm-up emails and its replies to what the network sends it).
    A connected mailbox sends through its own host."""
    sends = REPLIES * SEND_DAYS * AGENTMAIL_EMAIL_USD if hosted else 0.0
    return per_day * (SLOT_USD + sends)


def monthly_micro(per_day: int, hosted: bool = True) -> int:
    return price(monthly_cost_usd(per_day, hosted))


def ipt_cost_usd(hosted_sender: bool = False) -> float:
    """One placement test: a credit, plus the seed emails when an AgentMail inbox sends it."""
    return IPT_CREDIT_USD + (IPT_SEEDS * AGENTMAIL_EMAIL_USD if hosted_sender else 0.0)


def schedule_cost_usd(every: str, hosted_sender: bool = False) -> float:
    """A repeating test's 30-day period: the runs it holds on average, each one test."""
    return SCHEDULE_RUNS[every] * ipt_cost_usd(hosted_sender)


def schedule_micro(every: str, hosted_sender: bool = False) -> int:
    return price(schedule_cost_usd(every, hosted_sender))


MONITOR_MICRO = price(MONITOR_USD)

ENDPOINTS: dict[str, list[str]] = {
    "email.warmup": ["/account/limits", "/campaigns/smtp", "/campaigns/{campaign_id}",
                     "/campaigns/{campaign_id}/start-warmup", "/campaigns/{campaign_id}/pause-warmup",
                     "/campaigns/{campaign_id}/resume-warmup", "/campaigns/{campaign_id}/update-email-per-day",
                     "/campaigns/{campaign_id}/enable-ramp-up", "/campaigns/{campaign_id}/update-sending-schedule",
                     "/campaigns/{campaign_id}/update-response-rate", "/embed/form/secure", "/campaigns"],
    "email.warmup_status": ["/campaigns", "/campaigns/{campaign_id}", "/campaigns/{campaign_id}/get-health-score",
                            "/campaigns/{campaign_id}/get-metrics"],
    "email.placement_test": ["/inbox-placement-tests/copy-paste", "/inbox-placement-tests/connected-mailbox",
                             "/inbox-placement-tests/wallet", "/inbox-placement-tests/{test_id}/schedule"],
    "email.placement_results": ["/inbox-placement-tests", "/inbox-placement-tests/{test_id}",
                                "/inbox-placement-tests/{test_id}/results"],
    "email.blacklist_monitor": ["/blacklists", "/blacklists/{blacklist_id}"],
    "email.blacklist_status": ["/blacklists", "/blacklists/{blacklist_id}"],
}
VERIFIED: set[str] = {"email.warmup", "email.warmup_status", "email.placement_test", "email.placement_results",
                      "email.blacklist_monitor", "email.blacklist_status"}
PRICING: dict[str, dict[str, int]] = {
    "email.warmup": {"base": monthly_micro(1, hosted=False), "per_result": 0},
    "email.warmup_status": {"base": 0, "per_result": 0},
    "email.placement_test": {"base": price(ipt_cost_usd()), "per_result": 0},
    "email.placement_results": {"base": 0, "per_result": 0},
    "email.blacklist_monitor": {"base": MONITOR_MICRO, "per_result": 0},
    "email.blacklist_status": {"base": 0, "per_result": 0},
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _is_hosted(meta: dict | None) -> bool:
    """A warm-up on an AgentMail inbox (every row from before 2026-10-20), not a connected mailbox."""
    return (meta or {}).get("source", "agentmail") != "external"


def charge_plan(meta: dict | None, per_day: int, now: datetime | None = None, hosted: bool = True) -> dict:
    """What running a warm-up at per_day costs from now: a full period when
    none is paid, else the prorated difference when the volume goes above what
    the current period paid for. Cost and charge in micro-USD."""
    now = now or _now()
    through = _parse((meta or {}).get("charged_through"))
    if through is None or through <= now:
        return {"charge_micro": monthly_micro(per_day, hosted),
                "cost_micro": round(monthly_cost_usd(per_day, hosted) * 1_000_000), "new_period": True}
    paid = int((meta or {}).get("paid_per_day") or (meta or {}).get("emails_per_day") or 0)
    if per_day <= paid:
        return {"charge_micro": 0, "cost_micro": 0, "new_period": False}
    left = min(1.0, (through - now) / timedelta(days=RENEWAL_DAYS))
    cost_usd = (monthly_cost_usd(per_day, hosted) - monthly_cost_usd(paid, hosted)) * left
    return {"charge_micro": price(cost_usd), "cost_micro": round(cost_usd * 1_000_000), "new_period": False}


def _names(payload: dict, inbox_meta: dict) -> tuple[str, str]:
    first, last = str(payload.get("first_name") or "").strip(), str(payload.get("last_name") or "").strip()
    parts = str(inbox_meta.get("display_name") or "").split()
    if len(parts) >= 2:
        first, last = first or parts[0], last or " ".join(parts[1:])
    if not (first and last):
        raise err("invalid_request", "Warm-up emails are signed with a first and last name: pass first_name and last_name, "
                                     "or set the inbox's display_name to a full name with email.inbox (inbox_id + display_name).")
    return first[:255], last[:255]


def _whole(value, field: str, lo: int, hi: int, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip().isdigit():
        raise err("invalid_request", f"{field} must be a whole number from {lo} to {hi}.")
    n = int(value)
    if not lo <= n <= hi:
        raise err("invalid_request", f"{field} must be a whole number from {lo} to {hi}.")
    return n


def _timezone(value) -> str | None:
    tz = str(value or "").strip() or None
    if tz:
        try:
            ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError):
            raise err("invalid_request", "timezone must be an IANA name, e.g. America/New_York or Europe/Paris.")
    return tz


def _schedule(value) -> dict:
    """A repeat for a placement test: {"every", "config"} in Mailivery's schedule_config shape."""
    if not isinstance(value, dict):
        raise err("invalid_request", 'schedule is an object, e.g. {"every": "weekly", "hour": 9, "timezone": "Europe/Paris"}.')
    every = str(value.get("every") or "").strip().lower()
    if every not in SCHEDULE_RUNS:
        raise err("invalid_request", f"schedule.every must be one of {', '.join(SCHEDULE_RUNS)}.")
    config = {"hour": _whole(value.get("hour"), "schedule.hour", 0, 23, 9),
              "minute": _whole(value.get("minute"), "schedule.minute", 0, 59, 0),
              "timezone": _timezone(value.get("timezone")) or DEFAULT_TIMEZONE}
    if every in ("weekly", "bi_weekly"):
        config["day_of_week"] = _whole(value.get("day_of_week"), "schedule.day_of_week", 0, 6, 1)
    if every == "monthly":
        config["day_of_month"] = _whole(value.get("day_of_month"), "schedule.day_of_month", 1, 31, 1)
    return {"every": every, "config": config}


def _monitor_target(value) -> tuple[str, str]:
    """("domain" | "ip", the normalized domain or IP) for a blacklist monitor."""
    raw = str(value or "").strip().lower()
    for prefix in ("https://", "http://"):
        raw = raw.removeprefix(prefix)
    raw = raw.split("/")[0].split("@")[-1].removeprefix("www.")
    try:
        ip = ipaddress.ip_address(raw.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None:
        if not ip.is_global:
            raise err("invalid_request", "domain must be a public sending domain or IP address, not a private one.")
        return "ip", str(ip)
    raw = raw.split(":")[0].rstrip(".")
    if not _DOMAIN.match(raw):
        raise err("invalid_request", "domain must be a sending domain (getacme.com) or the IP address your mail leaves from.")
    return "domain", raw


def _html(body: str) -> str:
    """Mailivery takes an HTML body: plain text is escaped and its lines kept."""
    if "<" in body and ">" in body:
        return body
    return "<p>" + "<br>".join(html.escape(line) for line in body.splitlines()) + "</p>"


def _form(fields: dict) -> dict:
    """Multipart parts without filenames: Mailivery's connect endpoints take form-data, not JSON.
    Booleans go as the words "true" and "false": Mailivery refuses "1" (the 2026-09-29 smoke)."""
    return {k: (None, str(v)) for k, v in fields.items() if v is not None}


def _credentials(address: str, secret: str) -> dict:
    return {"smtp_host": SMTP_HOST, "smtp_port": SMTP_PORT, "smtp_username": address, "smtp_password": secret,
            "imap_host": IMAP_HOST, "imap_port": IMAP_PORT, "imap_username": address, "imap_email": address,
            "imap_password": secret}


def _message(body: dict) -> str:
    msg = str(body.get("message") or body.get("error") or "")
    errors = body.get("errors") or body.get("error")
    if isinstance(errors, dict):
        first = next((v[0] if isinstance(v, list) and v else v for v in errors.values()), "")
        if first and str(first) not in msg:
            msg = f"{msg}: {first}" if msg else str(first)
    return msg[:200]


def _pool(r: httpx.Response) -> dict:
    """The account's shared daily pool from GET /account/limits: total, used, available."""
    data = parse_json(r).get("data") if r.status_code < 400 else None
    pool = data.get("email_per_day") if isinstance(data, dict) else None
    return pool if isinstance(pool, dict) else {}


def _email_taken(body: dict) -> bool:
    errors = body.get("errors") or body.get("error") or {}
    return isinstance(errors, dict) and any("taken" in str(e).lower() for e in (errors.get("email") or []))


def _already_monitored(body: dict) -> bool:
    errors = body.get("errors") or {}
    found = errors.get("domain_ip") if isinstance(errors, dict) else None
    return any("exist" in str(e).lower() for e in (found if isinstance(found, list) else [found] if found else []))


def _monitor_slots_full(body: dict) -> bool:
    errors = body.get("errors")
    return isinstance(errors, dict) and "available_credit" in errors


def _bucket(b) -> tuple[int, dict]:
    b = b if isinstance(b, dict) else {}
    landed = b.get("landed In") or b.get("landed in") or {}
    return int(b.get("Total") or b.get("total") or 0), (landed if isinstance(landed, dict) else {})


def metrics_summary(data: dict, days: int = 14) -> dict:
    """Mailivery's per-date buckets ("Warm Up" sent from the inbox, "Replies"
    it sent back) over the last `days` dates, with where they landed on the
    recipient side. Unreadable or deleted copies stay out of the rates."""
    unknown = {"not_found_or_deleted", "*FAILED_TO_READ*"}
    sent = replies = inbox = spam = other = 0
    daily = []
    for day in sorted(data if isinstance(data, dict) else {})[-days:]:
        d = data[day] if isinstance(data[day], dict) else {}
        w_total, w_landed = _bucket(d.get("Warm Up") or d.get("warm up"))
        r_total, r_landed = _bucket(d.get("Replies") or d.get("replies"))
        day_inbox = day_spam = 0
        for landed in (w_landed, r_landed):
            for folder, n in landed.items():
                n = int(n or 0)
                if folder == "inbox":
                    day_inbox += n
                elif folder == "spam":
                    day_spam += n
                elif folder not in unknown:
                    other += n
        sent, replies, inbox, spam = sent + w_total, replies + r_total, inbox + day_inbox, spam + day_spam
        daily.append({"date": day, "sent": w_total, "replies": r_total, "inbox": day_inbox, "spam": day_spam})
    placed = inbox + spam + other
    return {"days": len(daily), "sent": sent, "replies": replies, "landed_inbox": inbox, "landed_spam": spam,
            "inbox_rate": round(inbox / placed, 3) if placed else None,
            "spam_rate": round(spam / placed, 3) if placed else None, "daily": daily}


def _rate(value) -> float | None:
    """Mailivery reports -1 for "no data yet": nothing, not a negative rate."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


def _pct(value) -> float | None:
    """A placement test reports percentages (85); RouterGrowth rates are fractions (0.85), like warm-up's."""
    return round(value / 100, 3) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _campaign_view(c: dict) -> dict:
    ramp = c.get("ramp_up_details") or {}
    return {"provider_status": c.get("status_code") or "", "emails_per_day": c.get("email_per_day"),
            "response_rate": c.get("response_rate"), "timezone": c.get("timezone") or "",
            "sent_today": c.get("emails_sent_today", c.get("outreach_today")),
            "scheduled_today": c.get("scheduled_for_today"),
            "ramp_up": {"status": c.get("ramp_up") or "", "speed": ramp.get("speed") or "",
                        "day": ramp.get("ramp_up_current_day_counter"), "days": ramp.get("ramp_up_days")},
            "spam_rate_14d": _rate(c.get("spam_rate_in_last_14_days")), "filter_id": c.get("filter_id") or ""}


def _status_step(meta: dict, campaign: dict, metrics: dict | None, health: dict | None = None) -> str:
    hosted = _is_hosted(meta)
    if (campaign or {}).get("status_code") == "connection-problem":
        if hosted:
            return "Mailivery lost its connection to this inbox: run email.warmup with action resume to reconnect it."
        return ("Mailivery lost its sign-in to this mailbox: run email.warmup with action connect for a fresh link, "
                "have the owner sign it in again, then run action resume.")
    if meta.get("status") == "paused_unpaid":
        return "Paused because the renewal could not be paid: top up, then run email.warmup with action resume."
    if meta.get("status") == "paused":
        return "Paused: nothing is sent. Resume with email.warmup (action resume)."
    spam_rate = (metrics or {}).get("spam_rate")
    if spam_rate is not None and spam_rate > 0.1:
        return ("More than 10% of warm-up mail lands in spam: keep cold volume low, check the health grade "
                "(SPF, DMARC, MX) and let the ramp run longer before sending.")
    spf = str((health or {}).get("spf") or "").lower()
    if spf and spf != "valid":
        domain = str(meta.get("inbox_id") or "").rpartition("@")[2] or "the domain"
        if not hosted:
            return (f"Mailivery reports SPF failed for {domain}: publish the SPF record your mail host gives you "
                    ", then check again tomorrow.")
        return (f"Mailivery reports SPF failed: it checks {domain} itself, and AgentMail publishes SPF on mail.{domain}, "
                "so mail still passes SPF and DMARC. Clear it by adding the root SPF record that email.domain lists for "
                f"{domain} (write it with domain.dns if RouterGrowth registered the domain), then check again tomorrow.")
    return "Warming. Keep cold volume at or below the warm-up volume until the ramp completes."


def _connect_view(name: str, meta: dict, now: datetime | None = None) -> dict:
    """A mailbox on its way in: connected (Mailivery has it, nothing warms) or still waiting for its owner."""
    now = now or _now()
    if meta.get("campaign_id"):
        return {"inbox_id": name, "source": "external", "status": "connected", "held": bool(meta.get("held")),
                "provider_status": meta.get("provider_status") or "", "connected_at": meta.get("connected_at") or "",
                "next_step": f"Connected, not warming: start it with email.warmup (action start, inbox_id {name}). "
                             "Nothing is charged until then."}
    expires = meta.get("link_expires_at") or ""
    if (_parse(expires) or now) > now:
        step = "Waiting for the mailbox owner to finish the link from email.warmup (action connect)."
    else:
        step = ("The connect link has expired. If the owner finished it, the mailbox shows here as connected within "
                "minutes; if not, run email.warmup with action connect for a fresh link.")
    return {"inbox_id": name, "source": "external", "status": "connecting", "link_expires_at": expires, "next_step": step}


def _placement(src: dict) -> dict:
    return {"inbox_rate": _pct(src.get("inbox_rate")), "spam_rate": _pct(src.get("spam_rate")),
            "promotions_rate": _pct(src.get("promotions_rate")), "blocked_rate": _pct(src.get("blocked_rate")),
            "not_delivered_rate": _pct(src.get("not_delivered_rate")),
            "inbox": src.get("inbox_count"), "spam": src.get("spam_count"), "promotions": src.get("promotions_count"),
            "blocked": src.get("blocked_count"), "not_delivered": src.get("not_delivered_count")}


def _test_step(item: dict) -> str:
    status, tid = item.get("status") or "", item.get("test_id") or ""
    if item.get("method") == "seed_list" and status == "pending_send":
        seeds = item.get("seed_list") or []
        return (f"Waiting for your email: send it from your sending tool to the {len(seeds)} seed addresses, with "
                f"{item.get('tracking_code') or 'the tracking code'} anywhere in the body, then check again about "
                "10 minutes after it went out.")
    if status in TEST_RUNNING or status == "pending_send":
        return "Running: the seed mailboxes are receiving and sorting the email. Check again in a few minutes."
    if status == "failed":
        return "The test failed at Mailivery. Run a new one with email.placement_test."
    rate = (item.get("placement") or {}).get("inbox_rate")
    if status != "completed" or rate is None:
        return f"Pass test_id {tid} for this test's placement by provider and by seed." if tid else ""
    if "providers" not in item:
        return f"Pass test_id {tid} for placement by provider, by seed, authentication and recommendations."
    if rate < 0.8:
        return ("Under 80% reached the inbox: fix what authentication and recommendations name, keep the inbox "
                "warming, and test again before sending more.")
    if rate < 0.9:
        return "Between 80% and 90% reached the inbox: fix what recommendations name before you scale volume."
    return "Healthy: 90% or more reached the inbox."


def _monitor_step(m: dict, detail: bool) -> str:
    detections = m.get("detections")
    if detections is None:
        return "First check pending: Mailivery checks a new monitor right away, then once a day."
    if detections:
        lists = m.get("listed_on") or []
        if detail and lists:
            return (f"{m['domain']} is listed on {', '.join(lists)}: request removal through each list's delisting "
                    "page, find what sent the mail that got it listed, and keep cold volume low until checks come back clean.")
        return (f"{m['domain']} is on {detections} blacklist(s) ({m.get('impact') or 'unknown'} impact): pass domain "
                "for which lists, then request removal on each list's delisting page.")
    return "Not listed on the last check. Mailivery checks once a day; a watch on this call reports the day that changes."


class MailiveryAdapter:
    provider_slug = "mailivery"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _org(self) -> str:
        org = (self.context or {}).get("organization_id")
        if not org:
            raise err("invalid_request", "email warm-up needs an organization context.")
        return str(org)

    def _resources(self):
        return (self.context or {}).get("resources")

    def _tag(self) -> str:
        return org_prefix(self._org())

    def _address(self, inbox_id) -> str:
        return path_id(inbox_id, "inbox_id").lower()

    def _hosted(self, address: str) -> dict | None:
        """The organization's AgentMail inbox row, None when AgentMail does not host this address for it."""
        res = self._resources()
        mail = res.for_provider("agentmail") if res else None
        row = (mail.get("inbox", address) or mail.find_by_external_id("inbox", address)) if mail else None
        if row and row["name"].endswith("@" + SHARED_DOMAIN):
            raise err("invalid_request", f"Inboxes on {SHARED_DOMAIN} cannot be warmed: the domain is the provider's. "
                                         "Warm an inbox on a domain you own.")
        return row

    def _mailbox(self, inbox_id) -> tuple[str, dict | None]:
        """(address, its AgentMail inbox row) for an inbox the organization
        created on a domain it owns, or (address, None) for a mailbox hosted
        elsewhere that it connected. Anything else is not its to touch."""
        address = self._address(inbox_id)
        inbox = self._hosted(address)
        if inbox:
            return inbox["name"], inbox
        res = self._resources()
        if res and (res.get("warmup", address) or res.get("connect", address)):
            return address, None
        raise err("forbidden", "inbox_id is not one of this workspace's inboxes; run email.inboxes to list them. "
                               "A mailbox hosted elsewhere (Google Workspace, Microsoft 365, any SMTP host) joins "
                               "with email.warmup action connect first.")

    def _warmup(self, address: str) -> dict | None:
        res = self._resources()
        return res.get("warmup", address) if res else None

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"mailivery does not serve {capability}.")
        self._org()
        if capability == "email.warmup_status":
            from .. import clients
            only = {"_client": clients.norm(payload["client"])} if payload.get("client") else {}
            return {"inbox_id": self._mailbox(payload["inbox_id"])[0], **only} if payload.get("inbox_id") else only
        if capability == "email.placement_test":
            return self._test_input(payload)
        if capability == "email.placement_results":
            return self._results_input(payload)
        if capability == "email.blacklist_monitor":
            return self._monitor_input(payload)
        if capability == "email.blacklist_status":
            return self._blacklists_input(payload)
        return self._warmup_input(payload)

    def _warmup_input(self, payload: dict) -> dict:
        action = str(payload.get("action") or "start").strip().lower()
        if action not in ACTIONS:
            raise err("invalid_request", f"action must be one of {', '.join(ACTIONS)}.")
        if action == "connect":
            address = self._address(payload.get("inbox_id"))
            if self._hosted(address):
                raise err("invalid_request", f"{address} is an AgentMail inbox of this workspace: it needs no connection, "
                                             "warm it with action start.")
            if not _EMAIL.match(address):
                raise err("invalid_request", "inbox_id is the address of the mailbox to connect, e.g. alex@getacme.com.")
            return {"inbox_id": address, "action": action, "_plan": {"op": "connect", **FREE}}
        address, inbox = self._mailbox(payload.get("inbox_id"))
        per_day = payload.get("emails_per_day")
        if per_day is not None:
            if isinstance(per_day, bool) or not isinstance(per_day, (int, str)) or not str(per_day).strip().isdigit():
                raise err("invalid_request", f"emails_per_day must be a whole number from 1 to {MAX_PER_DAY}.")
            per_day = int(per_day)
            if not 1 <= per_day <= MAX_PER_DAY:
                raise err("invalid_request", f"emails_per_day must be from 1 to {MAX_PER_DAY}: set it to the cold volume "
                                             f"you plan to send from this inbox, capped at {MAX_PER_DAY}.")
        ramp = str(payload.get("ramp_up") or "").strip().lower() or None
        if ramp and ramp not in SPEEDS:
            raise err("invalid_request", f"ramp_up must be one of {', '.join(SPEEDS)}.")
        tz = _timezone(payload.get("timezone"))
        current = self._warmup(address)
        if current is None:
            if inbox is None and action == "stop":
                plan = {"op": "disconnect", **FREE}
            elif action != "start":
                raise err("invalid_request", f"{address} is not warming up: start it with email.warmup (action start).")
            elif inbox is None:
                per_day = per_day or DEFAULT_PER_DAY
                plan = {"op": "create_external", "per_day": per_day, "ramp_up": ramp or "slow",
                        "timezone": tz or DEFAULT_TIMEZONE, **charge_plan(None, per_day, hosted=False)}
            else:
                first, last = _names(payload, inbox.get("meta") or {})
                per_day = per_day or DEFAULT_PER_DAY
                plan = {"op": "create", "per_day": per_day, "ramp_up": ramp or "slow", "timezone": tz or DEFAULT_TIMEZONE,
                        "first_name": first, "last_name": last, **charge_plan(None, per_day)}
        elif action in ("pause", "stop"):
            plan = {"op": action, **FREE}
        else:
            meta = current.get("meta") or {}
            per_day = per_day or int(meta.get("emails_per_day") or DEFAULT_PER_DAY)
            op = "resume" if action == "resume" or meta.get("status") != "active" else "update"
            plan = {"op": op, "per_day": per_day, "ramp_up": ramp, "timezone": tz,
                    **charge_plan(meta, per_day, hosted=_is_hosted(meta))}
        return {"inbox_id": address, "action": action, "_plan": plan}

    def _test_input(self, p: dict) -> dict:
        res = self._resources()
        action = str(p.get("action") or "create").strip().lower()
        if action not in ("create", "unschedule"):
            raise err("invalid_request", "action must be create or unschedule.")
        if action == "unschedule":
            test_id = path_id(p.get("test_id"), "test_id")
            row = res.get("placement_schedule", test_id) if res else None
            if not row or (row.get("meta") or {}).get("status") not in ("active", "paused_unpaid"):
                raise err("invalid_request", f"test {test_id} does not repeat: email.placement_results lists this "
                                             "workspace's tests and their schedules.")
            return {"action": action, "test_id": test_id, "_plan": {"op": "unschedule", **FREE}}
        method = str(p.get("method") or "seed_list").strip().lower()
        if method not in METHODS:
            raise err("invalid_request", f"method must be one of {', '.join(METHODS)}.")
        providers = str(p.get("providers") or "all").strip().lower()
        if providers not in PROVIDER_FILTERS:
            raise err("invalid_request", f"providers must be one of {', '.join(PROVIDER_FILTERS)}.")
        name = " ".join(str(p.get("name") or "").split())[:200] or f"Placement test {_now():%Y-%m-%d %H:%M}"
        subject = str(p.get("subject") or "").strip()[:500]
        body = str(p.get("body") or "").strip()
        out = {"action": action, "method": method, "name": name, "providers": providers, "subject": subject, "body": body}
        sender_hosted = False
        if method == "inbox":
            address, inbox = self._mailbox(p.get("inbox_id"))
            warm, connect = self._warmup(address), res.get("connect", address)
            cid = (warm or {}).get("external_id") or ((connect or {}).get("meta") or {}).get("campaign_id")
            if not cid:
                raise err("invalid_request", f"{address} is not connected at Mailivery yet: an inbox test is sent by Mailivery "
                                             "from a mailbox it warms. Start it with email.warmup first, or use method "
                                             "seed_list and send from any tool.")
            if not subject or len(body) < 10:
                raise err("invalid_request", "An inbox test sends a real email: pass subject and body (HTML or plain text, "
                                             "10 characters or more), the email you plan to send.")
            sender_hosted = inbox is not None
            out.update(inbox_id=address, campaign_id=str(cid))
        else:
            if p.get("schedule"):
                raise err("invalid_request", "A schedule repeats a test Mailivery sends itself, so it needs method inbox. "
                                             "A seed-list test reads the one email you send to its seeds.")
            from_email = str(p.get("from_email") or "").strip().lower()
            if from_email and not _EMAIL.match(from_email):
                raise err("invalid_request", "from_email is the address you will send the test from, e.g. alex@getacme.com.")
            out.update(from_email=from_email, from_name=str(p.get("from_name") or "").strip()[:255])
        schedule = _schedule(p["schedule"]) if p.get("schedule") else None
        test_usd = ipt_cost_usd(sender_hosted)
        cost_usd = test_usd + (schedule_cost_usd(schedule["every"], sender_hosted) if schedule else 0.0)
        out["_plan"] = {"op": "create", "schedule": schedule, "sender_hosted": sender_hosted,
                        "charge_micro": price(cost_usd), "cost_micro": round(cost_usd * 1_000_000),
                        "test_micro": price(test_usd), "test_cost_micro": round(test_usd * 1_000_000)}
        return out

    def _results_input(self, p: dict) -> dict:
        if p.get("test_id") in (None, ""):
            return {}
        test_id = path_id(p.get("test_id"), "test_id")
        if not self._resources().get("placement_test", test_id):
            raise err("forbidden", "test_id is not one of this workspace's placement tests; run email.placement_results "
                                   "without it to list them.")
        return {"test_id": test_id}

    def _monitor_input(self, p: dict) -> dict:
        action = str(p.get("action") or "add").strip().lower()
        if action not in ("add", "remove"):
            raise err("invalid_request", "action must be add or remove.")
        kind, target = _monitor_target(p.get("domain"))
        row = self._resources().get("blacklist", target)
        if action == "remove":
            if not row:
                raise err("invalid_request", f"{target} is not monitored by this workspace: email.blacklist_status lists "
                                             "its monitors.")
            plan = {"op": "remove", **FREE}
        elif row:
            plan = {"op": "exists", **FREE}
        else:
            plan = {"op": "add", "charge_micro": MONITOR_MICRO, "cost_micro": round(MONITOR_USD * 1_000_000),
                    "new_period": True}
        return {"domain": target, "type": kind, "action": action, "_plan": plan}

    def _blacklists_input(self, p: dict) -> dict:
        if not p.get("domain"):
            return {}
        _, target = _monitor_target(p.get("domain"))
        if not self._resources().get("blacklist", target):
            raise err("invalid_request", f"{target} is not monitored by this workspace: add it with email.blacklist_monitor.")
        return {"domain": target}

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=int((payload.get("_plan") or {}).get("charge_micro") or 0))

    def _mailivery(self, method: str, path: str, **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {get_settings().mailivery_api_key}", "Accept": "application/json",
                   "X-Request-ID": str(uuid.uuid4())}
        return httpx.request(method, f"{API_BASE}{path}", headers=headers, timeout=TIMEOUT_S, **kw)

    def _agentmail(self, method: str, path: str, **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {get_settings().agentmail_api_key}", "Content-Type": "application/json"}
        return httpx.request(method, f"{AGENTMAIL_BASE}{path}", headers=headers, timeout=TIMEOUT_S, **kw)

    def _mint_key(self, address: str) -> tuple[str, str] | RawProviderResponse:
        r = self._agentmail("POST", f"/inboxes/{address}/api-keys", json={"name": KEY_NAME, "permissions": KEY_PERMISSIONS})
        body = parse_json(r)
        if r.status_code >= 400 or not body.get("api_key"):
            return RawProviderResponse(r.status_code if r.status_code >= 400 else 502,
                                       {"code": "AGENTMAIL_KEY", "message": "AgentMail did not issue an inbox key: "
                                        + str(body.get("message") or body.get("fix") or body.get("name") or "")[:160]}, 0)
        return body["api_key"], str(body.get("api_key_id") or "")

    def revoke_keys(self, address: str, keep: str | None = None) -> None:
        """Delete every warm-up key on the inbox but `keep`. Best effort: a key
        that survives is scoped to one inbox and held by nobody."""
        try:
            r = self._agentmail("GET", f"/inboxes/{address}/api-keys", params={"limit": 100})
            keys = (parse_json(r).get("api_keys") or []) if r.status_code < 400 else []
            for k in keys:
                if isinstance(k, dict) and k.get("name") == KEY_NAME and k.get("api_key_id") and k["api_key_id"] != keep:
                    self._agentmail("DELETE", f"/inboxes/{address}/api-keys/{k['api_key_id']}")
        except httpx.HTTPError:
            pass

    def _fail(self, r: httpx.Response, started: float, **extra) -> RawProviderResponse:
        return RawProviderResponse(r.status_code, {**parse_json(r), **extra}, int((time.monotonic() - started) * 1000))

    def _ms(self, started: float) -> int:
        return int((time.monotonic() - started) * 1000)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if capability == "email.warmup_status":
                r = self._status(payload.get("inbox_id"), started)
                r.payload["_clients"], r.payload["_client"] = self._inbox_clients(), payload.get("_client") or ""
                return r
            if capability == "email.placement_test":
                return self._test(payload, started)
            if capability == "email.placement_results":
                return self._results(payload.get("test_id"), started)
            if capability == "email.blacklist_monitor":
                return self._monitor(payload, started)
            if capability == "email.blacklist_status":
                return self._blacklists(payload.get("domain"), started)
            plan = payload["_plan"]
            op = plan["op"]
            if op == "connect":
                return self._connect(payload["inbox_id"], started)
            if op == "create":
                return self._create(payload["inbox_id"], plan, started)
            if op == "create_external":
                return self._create_external(payload["inbox_id"], plan, started)
            if op == "disconnect":
                return self._disconnect(payload["inbox_id"], started)
            row = self._warmup(payload["inbox_id"])
            if row is None:
                return RawProviderResponse(404, {"code": "CAMPAIGN_NOT_FOUND", "message": "no warm-up on this inbox"}, 0)
            if op == "stop":
                return self._stop(payload["inbox_id"], row, started)
            if op == "pause":
                return self._pause(payload["inbox_id"], row, started)
            return self._update(payload["inbox_id"], row, plan, started)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "mailivery timed out"}, self._ms(started))
        except httpx.TransportError as e:
            return RawProviderResponse(503, {"error": f"mailivery unreachable: {e.__class__.__name__}"}, self._ms(started))

    def _create(self, address: str, plan: dict, started: float) -> RawProviderResponse:
        limits = self._mailivery("GET", "/account/limits")
        if limits.status_code >= 400:
            return self._fail(limits, started)
        pool = _pool(limits)
        if isinstance(pool.get("available"), (int, float)) and pool["available"] < plan["per_day"]:
            return RawProviderResponse(409, {"code": "POOL_FULL", "message": f"the warm-up pool has {pool['available']} "
                                             f"emails a day left, {plan['per_day']} asked"}, self._ms(started))
        minted = self._mint_key(address)
        if isinstance(minted, RawProviderResponse):
            return minted
        secret, key_id = minted
        try:
            fields = {"email": address, "first_name": plan["first_name"], "last_name": plan["last_name"],
                      "email_per_day": plan["per_day"], "response_rate": RESPONSE_RATE,
                      **_credentials(address, secret), "with_rampup": "true", "rampup_speed": plan["ramp_up"],
                      "sending_schedule_presets": SCHEDULE, "timezone": plan.get("timezone"), "tags": self._tag()}
            r = self._mailivery("POST", "/campaigns/smtp", files=_form(fields))
            body, adopted = parse_json(r), False
            if r.status_code == 400 and _email_taken(body):
                found = self._mailivery("GET", f"/campaigns/email/{address}")
                campaign = parse_json(found).get("data") if found.status_code < 400 else None
                if isinstance(campaign, dict) and campaign.get("id"):
                    fix = self._mailivery("PATCH", f"/campaigns/{campaign['id']}",
                                          data={"first_name": plan["first_name"], "last_name": plan["last_name"],
                                                **_credentials(address, secret)})
                    if fix.status_code >= 400:
                        self.revoke_keys(address, keep=None)
                        return self._fail(fix, started)
                    body, adopted = {"data": parse_json(fix).get("data") or campaign}, True
            campaign = body.get("data") if isinstance(body.get("data"), dict) else {}
            if not campaign.get("id"):
                self.revoke_keys(address, keep=None)
                return self._fail(r, started) if r.status_code >= 400 else RawProviderResponse(
                    502, {"message": "mailivery returned no campaign id"}, self._ms(started))
            cid = str(campaign["id"])
            go = self._mailivery("PATCH", f"/campaigns/{cid}/start-warmup")
            if go.status_code >= 400 and parse_json(go).get("code") != "CAMPAIGN_ALREADY_STARTED":
                if not adopted:
                    self._mailivery("DELETE", f"/campaigns/{cid}")
                self.revoke_keys(address, keep=None)
                return self._fail(go, started)
            if adopted:
                self._mailivery("PATCH", f"/campaigns/{cid}/update-email-per-day", data={"email_per_day": plan["per_day"]})
                self._mailivery("PATCH", f"/campaigns/{cid}/enable-ramp-up", data={"rampup_speed": plan["ramp_up"]})
                self.revoke_keys(address, keep=key_id)
        except httpx.HTTPError:
            self.revoke_keys(address, keep=None)
            raise
        now = _now()
        meta = {"inbox_id": address, "key_id": key_id, "emails_per_day": plan["per_day"], "paid_per_day": plan["per_day"],
                "ramp_up": plan["ramp_up"], "timezone": plan.get("timezone") or "", "status": "active",
                "filter_id": campaign.get("filter_id") or "", "started_at": now.isoformat(),
                "charged_through": (now + timedelta(days=RENEWAL_DAYS)).isoformat(), "last_charge_at": now.isoformat()}
        self._resources().put("warmup", address, cid, meta)
        return RawProviderResponse(200, {"op": "create", "campaign": campaign, "warmup": meta,
                                         "_billable": plan["charge_micro"] > 0}, self._ms(started))

    def _connect(self, address: str, started: float) -> RawProviderResponse:
        """A one-time link to Mailivery's hosted form, tagged so only this workspace can adopt what it creates."""
        res = self._resources()
        tag = "rgc-" + uuid.uuid4().hex[:12]
        r = self._mailivery("GET", "/embed/form/secure", params={"tags": f"{self._tag()},{tag}"})
        if r.status_code >= 400:
            return self._fail(r, started)
        body = parse_json(r)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        url = str(data.get("url") or "")
        if not url.startswith("https://"):
            return RawProviderResponse(502, {"message": "mailivery returned no https connect link"}, self._ms(started))
        try:
            ttl = int(data.get("expiresIn") or body.get("expiresIn") or LINK_TTL_S)
        except (TypeError, ValueError):
            ttl = LINK_TTL_S
        now = _now()
        old = res.get("connect", address) or {}
        old_meta = old.get("meta") or {}
        meta = {**old_meta, "inbox_id": address, "requested_at": now.isoformat(),
                "link_expires_at": (now + timedelta(seconds=ttl)).isoformat(),
                "tags": [*(old_meta.get("tags") or []), tag][-5:]}
        meta.pop("cancelled", None)
        res.put("connect", address, old.get("external_id") or "", meta)
        return RawProviderResponse(200, {"op": "connect", "connect_url": url, "expires_in": ttl, "connect": meta,
                                         "_billable": False}, self._ms(started))

    def _connected(self, tags: list[str], since: datetime | None) -> dict | None:
        """The one campaign the hosted form created under one of these one-off
        tags, newest tag first. More than one under a tag, or one older than
        the link, means the tag did not narrow the listing: nothing is adopted."""
        for tag in reversed(tags or []):
            try:
                r = self._mailivery("GET", "/campaigns", params={"tags": tag, "per_page": 0})
            except httpx.HTTPError:
                continue
            listed = parse_json(r).get("data") if r.status_code < 400 else None
            found = [c for c in (listed if isinstance(listed, list) else []) if isinstance(c, dict) and c.get("id")]
            if len(found) != 1:
                continue
            c = found[0]
            tags_seen = c.get("tags")
            if isinstance(tags_seen, list) and tag not in [str(t).strip() for t in tags_seen]:
                continue
            created = _parse(c.get("created_at"))
            if since is not None and created is not None and created < since - CLOCK_SKEW:
                c = {**c, "_before_link": True}
            return c
        return None

    def settle_connect(self, name: str, row: dict) -> dict:
        """Look for the mailbox a connect row's link created. Returns the row's
        meta, updated once Mailivery lists the mailbox, or {} once the row is
        gone (unanswered past CONNECT_KEEP, cancelled, or a mailbox another
        workspace holds). A mailbox found warming before the workspace started
        it is held paused."""
        res = self._resources()
        meta = dict(row.get("meta") or {})
        if meta.get("campaign_id"):
            return meta
        now = _now()
        campaign = self._connected(meta.get("tags") or [], _parse(meta.get("requested_at")))
        if campaign is None:
            if (_parse(meta.get("requested_at")) or now) + CONNECT_KEEP <= now:
                res.delete("connect", name)
                return {}
            return meta
        cid, email = str(campaign["id"]), str(campaign.get("email") or name).strip().lower()
        own = self._warmup(email)
        if own and str(own.get("external_id")) == cid:
            res.delete("connect", name)
            return {**meta, "campaign_id": cid, "email": email, "reconnected": True}
        if campaign.get("_before_link") or res.held_elsewhere("warmup", cid) or res.held_elsewhere("connect", cid):
            res.delete("connect", name)
            return {}
        if meta.get("cancelled"):
            if not res.held_elsewhere("warmup", cid):
                self._mailivery("DELETE", f"/campaigns/{cid}")
            res.delete("connect", name)
            return {}
        status = str(campaign.get("status_code") or "")
        if status == "active":
            if pause_campaign(cid):
                status, meta["held"] = "paused", True
        meta.update(campaign_id=cid, email=email, provider_status=status, connected_at=now.isoformat())
        if email != name:
            res.delete("connect", name)
        res.put("connect", email, cid, meta)
        return meta

    def _create_external(self, address: str, plan: dict, started: float) -> RawProviderResponse:
        res = self._resources()
        row = res.get("connect", address)
        meta = self.settle_connect(address, row) if row else {}
        if not meta.get("campaign_id"):
            return RawProviderResponse(404, {"code": "NOT_CONNECTED", "message": (
                f"{address} has not finished connecting: its owner signs it in through the link from email.warmup "
                "(action connect); run connect again if the link expired")}, self._ms(started))
        cid = meta["campaign_id"]
        if meta.get("email") and meta["email"] != address:
            return RawProviderResponse(404, {"code": "NOT_CONNECTED", "message": f"the mailbox connected as {meta['email']}: "
                                             f"start it with inbox_id {meta['email']}"}, self._ms(started))
        c = self._mailivery("GET", f"/campaigns/{cid}")
        if c.status_code == 404:
            res.delete("connect", address)
            return RawProviderResponse(404, {"code": "NOT_CONNECTED", "message": f"{address} is no longer connected at "
                                             "Mailivery: run email.warmup with action connect again"}, self._ms(started))
        if c.status_code >= 400:
            return self._fail(c, started, _external=True)
        campaign = parse_json(c).get("data") or {}
        pool = _pool(self._mailivery("GET", "/account/limits"))
        if isinstance(pool.get("available"), (int, float)) and pool["available"] < plan["per_day"]:
            return RawProviderResponse(409, {"code": "POOL_FULL", "message": f"the warm-up pool has {pool['available']} "
                                             f"emails a day left, {plan['per_day']} asked"}, self._ms(started))
        for step, data in (("update-email-per-day", {"email_per_day": plan["per_day"]}),
                           ("update-response-rate", {"response_rate": RESPONSE_RATE}),
                           ("enable-ramp-up", {"rampup_speed": plan["ramp_up"]}),
                           ("update-sending-schedule", {"timezone": plan["timezone"], "sending_schedule_preset": SCHEDULE})):
            r = self._mailivery("PATCH", f"/campaigns/{cid}/{step}", data=data)
            if r.status_code >= 400:
                return self._fail(r, started, _external=True)
        status, go = str(campaign.get("status_code") or ""), None
        if status in ("paused", "connection-problem"):
            go = self._mailivery("PATCH", f"/campaigns/{cid}/resume-warmup")
        elif status != "active":
            go = self._mailivery("PATCH", f"/campaigns/{cid}/start-warmup")
            if go.status_code >= 400 and parse_json(go).get("code") == "CAMPAIGN_ALREADY_STARTED":
                go = self._mailivery("PATCH", f"/campaigns/{cid}/resume-warmup")
        if go is not None and go.status_code >= 400 and parse_json(go).get("code") != "CAMPAIGN_ALREADY_STARTED":
            return self._fail(go, started, _external=True)
        now = _now()
        warm = {"inbox_id": address, "source": "external", "emails_per_day": plan["per_day"], "paid_per_day": plan["per_day"],
                "ramp_up": plan["ramp_up"], "timezone": plan["timezone"], "status": "active",
                "filter_id": campaign.get("filter_id") or "", "started_at": now.isoformat(),
                "charged_through": (now + timedelta(days=RENEWAL_DAYS)).isoformat(), "last_charge_at": now.isoformat()}
        res.put("warmup", address, cid, warm)
        res.delete("connect", address)
        return RawProviderResponse(200, {"op": "create", "campaign": campaign, "warmup": warm,
                                         "_billable": plan["charge_micro"] > 0}, self._ms(started))

    def _disconnect(self, address: str, started: float) -> RawProviderResponse:
        """Stop for a mailbox connected but never started: Mailivery deletes it and the sign-in it holds."""
        res = self._resources()
        row = res.get("connect", address)
        meta = self.settle_connect(address, row) if row else {}
        cid = meta.get("campaign_id")
        if cid and not res.held_elsewhere("warmup", cid):
            r = self._mailivery("DELETE", f"/campaigns/{cid}")
            if r.status_code >= 400 and r.status_code != 404:
                return self._fail(r, started, _external=True)
        if meta and not cid and (_parse(meta.get("link_expires_at")) or _now()) + CLOCK_SKEW > _now():
            res.put("connect", address, "", {**meta, "cancelled": True})
        else:
            res.delete("connect", meta.get("email") or address)
        return RawProviderResponse(200, {"op": "disconnect", "warmup": {"inbox_id": address, "source": "external",
                                                                         "status": "disconnected"}, "_billable": False},
                                   self._ms(started))

    def _gone(self, address: str, row: dict | None = None) -> None:
        """The campaign no longer exists at Mailivery: forget it, and its keys on an AgentMail inbox."""
        if _is_hosted(((row or self._warmup(address)) or {}).get("meta")):
            self.revoke_keys(address, keep=None)
        self._resources().delete("warmup", address)

    def _stop(self, address: str, row: dict, started: float) -> RawProviderResponse:
        r = self._mailivery("DELETE", f"/campaigns/{row['external_id']}")
        if r.status_code >= 400 and r.status_code != 404:
            return self._fail(r, started)
        self._gone(address, row)
        return RawProviderResponse(200, {"op": "stop", "warmup": {**(row.get("meta") or {}), "status": "stopped"},
                                         "_billable": False}, self._ms(started))

    def _pause(self, address: str, row: dict, started: float) -> RawProviderResponse:
        r = self._mailivery("PATCH", f"/campaigns/{row['external_id']}/pause-warmup")
        body = parse_json(r)
        if r.status_code == 404:
            self._gone(address, row)
            return self._fail(r, started)
        if r.status_code >= 400 and body.get("code") != "CAMPAIGN_ALREADY_PAUSED":
            return self._fail(r, started)
        meta = {**(row.get("meta") or {}), "status": "paused"}
        self._resources().put("warmup", address, row["external_id"], meta)
        return RawProviderResponse(200, {"op": "pause", "warmup": meta, "_billable": False}, self._ms(started))

    def _resume(self, address: str, row: dict, meta: dict) -> httpx.Response:
        """Resume, reconnecting an AgentMail inbox once with a fresh inbox key
        when Mailivery says the stored SMTP/IMAP credentials stopped working.
        A connected mailbox signs in again through action connect instead."""
        cid = row["external_id"]
        r = self._mailivery("PATCH", f"/campaigns/{cid}/resume-warmup")
        body = parse_json(r)
        if r.status_code < 400 or body.get("code") == "CAMPAIGN_ALREADY_STARTED" or not _is_hosted(meta):
            return r
        if body.get("code") != "VALIDATION_CREDENTIALS_ERROR" and "credential" not in _message(body).lower():
            return r
        minted = self._mint_key(address)
        if isinstance(minted, RawProviderResponse):
            return r
        secret, key_id = minted
        fix = self._mailivery("PATCH", f"/campaigns/{cid}", data=_credentials(address, secret))
        if fix.status_code >= 400:
            self.revoke_keys(address, keep=meta.get("key_id"))
            return fix
        self.revoke_keys(address, keep=key_id)
        meta["key_id"] = key_id
        return self._mailivery("PATCH", f"/campaigns/{cid}/resume-warmup")

    def _update(self, address: str, row: dict, plan: dict, started: float) -> RawProviderResponse:
        cid, meta = row["external_id"], dict(row.get("meta") or {})
        extra = {} if _is_hosted(meta) else {"_external": True}
        if plan["op"] == "resume":
            r = self._resume(address, row, meta)
            if r.status_code >= 400 and parse_json(r).get("code") != "CAMPAIGN_ALREADY_STARTED":
                if r.status_code == 404:
                    self._gone(address, row)
                return self._fail(r, started, **extra)
        if plan["per_day"] != int(meta.get("emails_per_day") or 0):
            if plan["per_day"] > int(meta.get("emails_per_day") or 0):
                limits = self._mailivery("GET", "/account/limits")
                pool = _pool(limits)
                more = plan["per_day"] - int(meta.get("emails_per_day") or 0)
                if isinstance(pool.get("available"), (int, float)) and pool["available"] < more:
                    return RawProviderResponse(409, {"code": "POOL_FULL", "message": f"the warm-up pool has {pool['available']} "
                                                     f"emails a day left, {more} more asked"}, self._ms(started))
            r = self._mailivery("PATCH", f"/campaigns/{cid}/update-email-per-day", data={"email_per_day": plan["per_day"]})
            if r.status_code >= 400:
                if r.status_code == 404:
                    self._gone(address, row)
                return self._fail(r, started, **extra)
            meta["emails_per_day"] = plan["per_day"]
        if plan.get("ramp_up"):
            r = self._mailivery("PATCH", f"/campaigns/{cid}/enable-ramp-up", data={"rampup_speed": plan["ramp_up"]})
            if r.status_code >= 400:
                return self._fail(r, started, **extra)
            meta["ramp_up"] = plan["ramp_up"]
        if plan.get("timezone"):
            r = self._mailivery("PATCH", f"/campaigns/{cid}/update-sending-schedule",
                                data={"timezone": plan["timezone"], "sending_schedule_preset": SCHEDULE})
            if r.status_code >= 400:
                return self._fail(r, started, **extra)
            meta["timezone"] = plan["timezone"]
        now = _now()
        meta["status"] = "active"
        meta.pop("unpaid_since", None)
        if plan["new_period"]:
            meta.update(charged_through=(now + timedelta(days=RENEWAL_DAYS)).isoformat(), last_charge_at=now.isoformat(),
                        paid_per_day=plan["per_day"])
        elif plan["charge_micro"]:
            meta["paid_per_day"] = max(plan["per_day"], int(meta.get("paid_per_day") or 0))
        self._resources().put("warmup", address, cid, meta)
        return RawProviderResponse(200, {"op": plan["op"], "warmup": meta, "_billable": plan["charge_micro"] > 0},
                                   self._ms(started))

    def _inbox_clients(self) -> dict:
        """Mailbox address -> its client (its own, else its domain's), for the hosted inboxes of the workspace."""
        res = self._resources()
        if not res:
            return {}
        try:
            mail = res.for_provider("agentmail")
            of_domain = {d["name"]: (d.get("meta") or {}).get("client") or "" for d in mail.everything("domain")}
            return {i["name"]: (i.get("meta") or {}).get("client") or of_domain.get((i.get("meta") or {}).get("domain"), "")
                    for i in mail.everything("inbox")}
        except Exception:
            return {}

    def _status(self, address: str | None, started: float) -> RawProviderResponse:
        res = self._resources()
        if address:
            rows = [r for r in [res.get("warmup", address)] if r]
            pending = [] if rows else [r for r in [res.get("connect", address)] if r]
        else:
            rows = res.list("warmup") if res else []
            pending = res.list("connect") if res else []
        connects = []
        for c in pending:
            meta = self.settle_connect(c["name"], c)
            if meta and not meta.get("reconnected") and not meta.get("cancelled"):
                connects.append({"name": meta.get("email") or c["name"], "meta": meta})
        if not rows:
            return RawProviderResponse(200, {"warmups": [], "connects": connects, "inbox_id": address or ""},
                                       self._ms(started))
        if address:
            row = rows[0]
            cid = row["external_id"]
            c = self._mailivery("GET", f"/campaigns/{cid}", params={"include_rampup_details": "true"})
            if c.status_code >= 400:
                return self._fail(c, started)
            h = self._mailivery("PATCH", f"/campaigns/{cid}/get-health-score")
            m = self._mailivery("PATCH", f"/campaigns/{cid}/get-metrics")
            views = [{"row": row, "campaign": parse_json(c).get("data") or {},
                      "health": (parse_json(h).get("data") or {}) if h.status_code < 400 else {},
                      "metrics": (parse_json(m).get("data") or {}) if m.status_code < 400 else None}]
        else:
            r = self._mailivery("GET", "/campaigns", params={"tags": self._tag(), "per_page": 0})
            if r.status_code >= 400:
                return self._fail(r, started)
            listed = parse_json(r).get("data")
            by_email = {str(c.get("email") or "").lower(): c for c in (listed if isinstance(listed, list) else [])
                        if isinstance(c, dict)}
            views = [{"row": row, "campaign": by_email.get(row["name"], {}), "health": None, "metrics": None} for row in rows]
        return RawProviderResponse(200, {"warmups": views, "connects": connects, "inbox_id": address or ""},
                                   self._ms(started))

    def _test(self, payload: dict, started: float) -> RawProviderResponse:
        res, plan = self._resources(), payload["_plan"]
        if plan["op"] == "unschedule":
            return self._unschedule(payload["test_id"], started)
        schedule = plan.get("schedule")
        if schedule:
            w = self._mailivery("GET", "/inbox-placement-tests/wallet")
            credits = ((parse_json(w).get("data") or {}) if w.status_code < 400 else {}).get("available_credits")
            need = math.ceil(SCHEDULE_RUNS[schedule["every"]]) + 1
            if isinstance(credits, (int, float)) and not isinstance(credits, bool) and credits < need:
                return RawProviderResponse(409, {"code": "IPT_CREDITS_OUT", "message": f"the platform has {credits} placement "
                                                 f"test credits left, {need} needed for this test and its first 30 days"},
                                           self._ms(started))
        name = f"{self._tag()} {payload['name']}"[:255]
        if payload["method"] == "inbox":
            cid = payload["campaign_id"]
            r = self._mailivery("POST", "/inbox-placement-tests/connected-mailbox", json={
                "campaign_id": int(cid) if cid.isdigit() else cid, "test_name": name, "subject": payload["subject"],
                "email_body": _html(payload["body"]), "provider_filter": payload["providers"], "auto_start": True})
        else:
            req = {"test_name": name, "subject": payload["subject"] or payload["name"],
                   "provider_filter": payload["providers"], "schedule_type": "one_time"}
            for ours, theirs in (("body", "email_body"), ("from_email", "from_email"), ("from_name", "from_name")):
                if payload.get(ours):
                    req[theirs] = payload[ours]
            r = self._mailivery("POST", "/inbox-placement-tests/copy-paste", json=req)
        body = parse_json(r)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if r.status_code >= 400 or not data.get("id"):
            return self._fail(r, started) if r.status_code >= 400 else RawProviderResponse(
                502, {"message": "mailivery returned no test id"}, self._ms(started))
        tid, now = str(data["id"]), _now()
        meta = {"test_id": tid, "name": payload["name"], "method": payload["method"], "providers": payload["providers"],
                "inbox_id": payload.get("inbox_id") or "", "created_at": now.isoformat(),
                "seed_list": data.get("seed_list") or [], "tracking_code": data.get("body_tracking_code") or ""}
        res.put("placement_test", tid, tid, meta)
        out = {"op": "create", "test": data, "placement_test": meta, "_billable": True}
        if schedule:
            s = self._mailivery("POST", f"/inbox-placement-tests/{tid}/schedule", json={
                "schedule_type": schedule["every"], "schedule_config": schedule["config"], "enabled": True})
            if s.status_code < 400:
                sdata = parse_json(s).get("data")
                smeta = {"test_id": tid, "every": schedule["every"], "config": schedule["config"],
                         "inbox_id": payload.get("inbox_id") or "", "sender_hosted": plan["sender_hosted"], "status": "active",
                         "next_run_at": (sdata if isinstance(sdata, dict) else {}).get("next_run_at") or "",
                         "started_at": now.isoformat(), "last_charge_at": now.isoformat(),
                         "charged_through": (now + timedelta(days=RENEWAL_DAYS)).isoformat()}
                res.put("placement_schedule", tid, tid, smeta)
                out["schedule"] = smeta
            else:
                out["schedule_failed"] = _message(parse_json(s)) or f"HTTP {s.status_code}"
        return RawProviderResponse(200, out, self._ms(started))

    def _unschedule(self, test_id: str, started: float) -> RawProviderResponse:
        res = self._resources()
        meta = dict((res.get("placement_schedule", test_id) or {}).get("meta") or {})
        r = disable_schedule(test_id, meta)
        if r is not None and r.status_code >= 400 and r.status_code != 404:
            return self._fail(r, started)
        meta.update(status="stopped", stopped_at=_now().isoformat())
        res.put("placement_schedule", test_id, test_id, meta)
        return RawProviderResponse(200, {"op": "unschedule", "schedule": meta, "_billable": False}, self._ms(started))

    def _results(self, test_id: str | None, started: float) -> RawProviderResponse:
        res = self._resources()
        schedules = {s["name"]: s for s in (res.list("placement_schedule") if res else [])}
        if test_id:
            row = res.get("placement_test", test_id)
            r = self._mailivery("GET", f"/inbox-placement-tests/{test_id}")
            if r.status_code >= 400:
                return self._fail(r, started)
            test = parse_json(r).get("data") or {}
            results = None
            if test.get("status") == "completed":
                rr = self._mailivery("GET", f"/inbox-placement-tests/{test_id}/results")
                results = parse_json(rr).get("data") if rr.status_code < 400 else None
            return RawProviderResponse(200, {"tests": [{"row": row, "test": test, "results": results,
                                                        "schedule": schedules.get(test_id)}], "test_id": test_id},
                                       self._ms(started))
        rows = res.list("placement_test") if res else []
        if not rows:
            return RawProviderResponse(200, {"tests": [], "test_id": ""}, self._ms(started))
        r = self._mailivery("GET", "/inbox-placement-tests", params={"search": self._tag(), "per_page": 0})
        if r.status_code >= 400:
            return self._fail(r, started)
        listed = parse_json(r).get("data")
        by_id = {str(t.get("id")): t for t in (listed if isinstance(listed, list) else []) if isinstance(t, dict)}
        rows.sort(key=lambda row: str((row.get("meta") or {}).get("created_at") or ""), reverse=True)
        views = [{"row": row, "test": by_id.get(row["name"], {}), "results": None, "schedule": schedules.get(row["name"])}
                 for row in rows]
        return RawProviderResponse(200, {"tests": views, "test_id": ""}, self._ms(started))

    def _monitor_id(self, target: str) -> str | None:
        r = self._mailivery("GET", "/blacklists")
        listed = parse_json(r).get("data") if r.status_code < 400 else None
        for m in listed if isinstance(listed, list) else []:
            if isinstance(m, dict) and str(m.get("domain_ip") or "").strip().lower() == target and m.get("id"):
                return str(m["id"])
        return None

    def _monitor(self, payload: dict, started: float) -> RawProviderResponse:
        res, op, target = self._resources(), payload["_plan"]["op"], payload["domain"]
        row = res.get("blacklist", target)
        if op == "exists":
            return RawProviderResponse(200, {"op": "exists", "blacklist": row["meta"], "_billable": False}, self._ms(started))
        if op == "remove":
            if row and not res.held_elsewhere("blacklist", row["external_id"]):
                r = self._mailivery("DELETE", f"/blacklists/{row['external_id']}")
                if r.status_code >= 400 and r.status_code != 404:
                    return self._fail(r, started)
            res.delete("blacklist", target)
            return RawProviderResponse(200, {"op": "remove", "blacklist": {**((row or {}).get("meta") or {}),
                                                                           "status": "removed"}, "_billable": False},
                                       self._ms(started))
        r = self._mailivery("POST", "/blacklists", json={"monitor_name": target[:20], "domain_ip": target})
        body = parse_json(r)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        mid, shared = (str(data["id"]) if data.get("id") else None), False
        if mid is None and r.status_code in (400, 422) and _already_monitored(body):
            mid, shared = self._monitor_id(target), True
        if mid is None:
            return self._fail(r, started) if r.status_code >= 400 else RawProviderResponse(
                502, {"message": "mailivery returned no monitor id"}, self._ms(started))
        now = _now()
        meta = {"domain": target, "type": payload["type"], "status": "active", "started_at": now.isoformat(),
                "last_charge_at": now.isoformat(), "charged_through": (now + timedelta(days=RENEWAL_DAYS)).isoformat()}
        res.put("blacklist", target, mid, meta)
        return RawProviderResponse(200, {"op": "add", "blacklist": meta, "shared": shared, "_billable": True},
                                   self._ms(started))

    def _blacklists(self, domain: str | None, started: float) -> RawProviderResponse:
        res = self._resources()
        rows = [r for r in ([res.get("blacklist", domain)] if domain else (res.list("blacklist") if res else [])) if r]
        if not rows:
            return RawProviderResponse(200, {"monitors": [], "checks": [], "domain": domain or ""}, self._ms(started))
        r = self._mailivery("GET", "/blacklists")
        if r.status_code >= 400:
            return self._fail(r, started)
        listed = parse_json(r).get("data")
        by_id = {str(m.get("id")): m for m in (listed if isinstance(listed, list) else []) if isinstance(m, dict)}
        checks = []
        if domain:
            h = self._mailivery("GET", f"/blacklists/{rows[0]['external_id']}", params={"page": 1})
            if h.status_code == 404:
                res.delete("blacklist", domain)
            if h.status_code >= 400:
                return self._fail(h, started)
            page = parse_json(h).get("data")
            checks = page.get("data") if isinstance(page, dict) and isinstance(page.get("data"), list) else []
        return RawProviderResponse(200, {"monitors": [{"row": row, "monitor": by_id.get(str(row["external_id"]), {})}
                                                      for row in rows], "checks": checks, "domain": domain or ""},
                                   self._ms(started))

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        body, code = response.payload, response.status_code
        detail = _message(body) or str(body.get("code") or "")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="mailivery timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="mailivery rate limit")
        if body.get("code") == "AGENTMAIL_KEY":
            return Outcome("provider_error", billable=False, detail=detail)
        if code == 401:
            return Outcome("provider_error", billable=False, detail="mailivery rejected the platform credentials")
        if body.get("code") in ("POOL_FULL", "EMAIL_PER_DAY_LIMIT_EXCEED"):
            return Outcome("provider_error", billable=False,
                           detail=f"the platform's warm-up pool is full ({detail}); nothing was charged")
        if body.get("code") in ("IPT_CREDITS_OUT", "IPT_INSUFFICIENT_CREDITS"):
            return Outcome("provider_error", billable=False,
                           detail=f"the platform's placement test credits are used up ({detail}); nothing was charged")
        if _monitor_slots_full(body):
            return Outcome("provider_error", billable=False,
                           detail="the platform's blacklist monitor slots are full; nothing was charged")
        if body.get("code") == "VALIDATION_CREDENTIALS_ERROR":
            return Outcome("provider_error", billable=False,
                           detail="Mailivery could not sign in to the inbox over SMTP/IMAP; nothing was charged"
                                  + (". Sign it in again with email.warmup action connect, then resume." if body.get("_external") else ""))
        if body.get("code") == "NOT_CONNECTED":
            return Outcome("no_match", billable=False, detail=detail)
        if code == 404:
            billing = CAPABILITIES[capability]["billing"]
            gone = {"email.placement_test": "the test no longer exists at the provider",
                    "email.placement_results": "the test no longer exists at the provider",
                    "email.blacklist_monitor": "the monitor no longer exists at the provider; add it again with email.blacklist_monitor",
                    "email.blacklist_status": "the monitor no longer exists at the provider; add it again with email.blacklist_monitor",
                    }.get(capability, "the warm-up no longer exists at the provider; start it again with email.warmup")
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=gone)
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"mailivery HTTP {code}: {detail}")
        if capability == "email.warmup_status":
            return Outcome("succeeded", billable=False,
                           detail="" if body.get("warmups") or body.get("connects") else "no warm-up yet")
        if capability == "email.placement_results":
            return Outcome("succeeded", billable=False, detail="" if body.get("tests") else "no placement test yet")
        if capability == "email.blacklist_status":
            return Outcome("succeeded", billable=False, detail="" if body.get("monitors") else "no monitor yet")
        return Outcome("succeeded", billable=bool(body.get("_billable")))

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if response.status_code >= 400 or not response.payload.get("_billable"):
            return 0, "estimated"
        plan = payload.get("_plan") or {}
        if capability == "email.placement_test" and response.payload.get("schedule_failed"):
            return int(plan.get("test_cost_micro") or 0), "estimated"
        return int(plan.get("cost_micro") or 0), "estimated"

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """A test whose schedule Mailivery refused is charged as the one test that ran."""
        if capability == "email.placement_test" and response.payload.get("schedule_failed"):
            return int((payload.get("_plan") or {}).get("test_micro") or 0)
        return None

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if capability == "email.warmup_status":
            return self._normalize_status(b)
        if capability == "email.placement_test":
            return self._normalize_test(b)
        if capability == "email.placement_results":
            tests = [self._test_view(v) for v in b.get("tests") or []]
            if not tests:
                step = "No placement test yet: run email.placement_test (method seed_list works with any sending tool)."
            elif len(tests) == 1:
                step = tests[0]["next_step"]
            else:
                step = "Pass test_id for one test's placement by provider and by seed, authentication and recommendations."
            return {"tests": tests, "count": len(tests), "next_step": step}
        if capability == "email.blacklist_monitor":
            return self._normalize_monitor(b)
        if capability == "email.blacklist_status":
            return self._normalize_blacklists(b)
        meta, op = b.get("warmup") or {}, b.get("op") or ""
        status = meta.get("status") or ""
        fid = meta.get("filter_id") or ""
        if op == "connect":
            c = b.get("connect") or {}
            address = c.get("inbox_id") or ""
            minutes = max(1, int(b.get("expires_in") or LINK_TTL_S) // 60)
            return {"inbox_id": address, "action": "connect", "status": "connecting", "connect_url": b.get("connect_url") or "",
                    "expires_in": b.get("expires_in"), "emails_per_day": None, "ramp_up": "", "timezone": "", "filter_id": "",
                    "charged_through": "",
                    "next_step": (f"Send the mailbox owner to connect_url: it works once and expires in about {minutes} "
                                  f"minutes. They sign {address} in on Mailivery's form (Google Workspace, Microsoft 365 or "
                                  "any SMTP host), so RouterGrowth never sees a password. email.warmup_status then lists it "
                                  f"as connected; start it with email.warmup (action start, inbox_id {address}). Nothing is "
                                  "charged until start.")}
        if op == "disconnect":
            step = "Disconnected: Mailivery deletes the mailbox and the sign-in it held. Nothing was charged."
        elif op == "stop":
            step = (("Stopped: the inbox is out of the warm-up network, the key Mailivery held is revoked, and billing ends. "
                     if _is_hosted(meta) else
                     "Stopped: the mailbox is out of the warm-up network, Mailivery dropped its sign-in, and billing ends. ")
                    + "Its warm-up history is gone at the provider.")
        elif op == "pause":
            step = (f"Paused: nothing is sent. Resume with action resume; the period already paid runs to "
                    f"{str(meta.get('charged_through') or '')[:10]} and is not refunded.")
        else:
            reading = ("skip those threads when reading replies with email.messages." if _is_hosted(meta)
                       else "skip those threads when you read replies.")
            step = (f"Warming on a {meta.get('ramp_up') or 'slow'} ramp to {meta.get('emails_per_day')} emails a day, "
                    f"weekdays 8am to 6pm {meta.get('timezone') or 'in the account timezone'}. Check progress with "
                    "email.warmup_status. Keep cold volume at or below the "
                    "warm-up volume until the ramp completes."
                    + (f" Warm-up mail from the network reaches this inbox and carries {fid} in its signature: "
                       + reading if fid else ""))
        return {"inbox_id": meta.get("inbox_id") or "", "action": op, "status": status,
                "emails_per_day": meta.get("emails_per_day"), "ramp_up": meta.get("ramp_up") or "",
                "timezone": meta.get("timezone") or "", "filter_id": fid,
                "charged_through": meta.get("charged_through") or "", "next_step": step}

    def _normalize_status(self, b: dict) -> dict:
        out = []
        for v in b.get("warmups") or []:
            meta, campaign = v["row"].get("meta") or {}, v.get("campaign") or {}
            metrics = metrics_summary(v["metrics"]) if v.get("metrics") is not None else None
            health = v.get("health")
            item = {"inbox_id": v["row"]["name"], "source": "agentmail" if _is_hosted(meta) else "external",
                    "status": meta.get("status") or "", **_campaign_view(campaign),
                    "filter_id": campaign.get("filter_id") or meta.get("filter_id") or "",
                    "charged_through": meta.get("charged_through") or "", "started_at": meta.get("started_at") or "",
                    "next_step": _status_step(meta, campaign, metrics, health)}
            if item["emails_per_day"] is None:
                item["emails_per_day"] = meta.get("emails_per_day")
            if health is not None:
                item["health"] = {"grade": health.get("grade") or "", "spf": health.get("spf") or "",
                                  "dmarc": health.get("dmarc") or "", "mx": health.get("mx") or "",
                                  "domain_age_days": health.get("domain_age"),
                                  "warmup_days": health.get("warmup_duration_days")}
            if metrics is not None:
                item["last_14_days"] = metrics
            item["client"] = (b.get("_clients") or {}).get(item["inbox_id"]) or None
            out.append(item)
        out += [_connect_view(c["name"], c["meta"]) for c in b.get("connects") or []]
        if b.get("_client"):
            out = [i for i in out if i.get("client") == b["_client"]]
        by_client: dict = {}
        for i in out:
            if not i.get("client"):
                continue
            c = by_client.setdefault(i["client"], {"client": i["client"], "inboxes": 0, "emails_per_day": 0,
                                                   "worst_spam_rate_14d": None})
            c["inboxes"] += 1
            c["emails_per_day"] += int(i.get("emails_per_day") or 0)
            rate = i.get("spam_rate_14d")
            if isinstance(rate, (int, float)) and (c["worst_spam_rate_14d"] is None or rate > c["worst_spam_rate_14d"]):
                c["worst_spam_rate_14d"] = rate
        if len(out) == 1 and ("health" in out[0] or out[0]["status"] in ("connected", "connecting")):
            step = out[0]["next_step"]
        elif out:
            step = "Pass inbox_id for one inbox's health grade and inbox placement over the last 14 days."
        elif b.get("inbox_id"):
            step = f"{b['inbox_id']} is not warming up: start it with email.warmup."
        else:
            step = ("No warm-up yet: start one on an inbox from email.inboxes with email.warmup, or connect a mailbox "
                    "hosted elsewhere with action connect.")
        return {"warmups": out, "count": len(out), "next_step": step,
                **({"by_client": sorted(by_client.values(), key=lambda c: c["client"])} if by_client else {})}

    def _normalize_test(self, b: dict) -> dict:
        if b.get("op") == "unschedule":
            s = b.get("schedule") or {}
            return {"test_id": s.get("test_id") or "", "action": "unschedule", "status": "stopped",
                    "schedule": {"every": s.get("every") or "", "status": "stopped"},
                    "next_step": "Stopped repeating. The period already paid is not refunded; past results stay readable "
                                 "with email.placement_results."}
        test, meta = b.get("test") or {}, b.get("placement_test") or {}
        tid, seeds = meta.get("test_id") or str(test.get("id") or ""), test.get("seed_list") or []
        out = {"test_id": tid, "action": "create", "name": meta.get("name") or "", "method": meta.get("method") or "",
               "status": test.get("status") or "", "seeds": test.get("total_seeds"), "seed_list": seeds,
               "tracking_code": test.get("body_tracking_code") or "",
               "estimated_completion": test.get("estimated_completion") or ""}
        if meta.get("method") == "seed_list":
            step = (f"Add these {len(seeds)} seed addresses as recipients of the email you want to test in your sending "
                    f"tool (Instantly, Smartlead, email.send or any other), put {out['tracking_code'] or 'the tracking code'} "
                    f"anywhere in its body, and send it. Placement shows in email.placement_results (test_id {tid}) "
                    "about 10 minutes after it went out.")
        else:
            step = (f"Mailivery is sending the test from {meta.get('inbox_id')} to {out['seeds'] or 'its'} seed mailboxes. "
                    f"Read placement with email.placement_results (test_id {tid}) in about 15 minutes.")
        s = b.get("schedule")
        if s:
            c = s.get("config") or {}
            out["schedule"] = {"every": s["every"], "status": s["status"], "next_run_at": s.get("next_run_at") or "",
                               "charged_through": s.get("charged_through") or "", **c}
            step += (f" It repeats {s['every'].replace('_', '-')} at {int(c.get('hour', 9)):02d}:{int(c.get('minute', 0)):02d} "
                     f"{c.get('timezone')}, charged per 30 days; stop it with action unschedule.")
        if b.get("schedule_failed"):
            step += f" The schedule was refused ({b['schedule_failed']}): this run is charged as one test."
        out["next_step"] = step
        return out

    def _test_view(self, v: dict) -> dict:
        row = v.get("row") or {}
        meta, test, res = row.get("meta") or {}, v.get("test") or {}, v.get("results") or {}
        status = str(test.get("status") or "")
        item = {"test_id": meta.get("test_id") or row.get("name") or "", "name": meta.get("name") or "",
                "method": meta.get("method") or "", "inbox_id": meta.get("inbox_id") or "", "status": status,
                "created_at": meta.get("created_at") or "",
                "completed_at": test.get("completed_at") or res.get("completed_at") or ""}
        summary = res.get("placement") or test.get("test_result") or {}
        if summary:
            item["placement"] = _placement(summary)
        if res:
            totals = res.get("summary") or {}
            item["seeds"], item["detected"] = totals.get("total_emails"), totals.get("detected_emails")
            item["providers"] = [{"provider": k, "total": p.get("total_emails", p.get("total")),
                                  "inbox": p.get("inbox_count", p.get("inbox")), "spam": p.get("spam_count", p.get("spam")),
                                  "promotions": p.get("promotions_count", p.get("promotions")),
                                  "inbox_rate": _pct(p.get("inbox_rate"))}
                                 for k, p in (res.get("provider_breakdown") or {}).items() if isinstance(p, dict)]
            tech = res.get("technical_insights") or {}
            item["authentication"] = tech.get("authentication") or {}
            item["domain_reputation"], item["ip_reputation"] = tech.get("domain_reputation"), tech.get("ip_reputation")
            item["recommendations"] = [str(x) for x in res.get("recommendations") or []][:10]
            item["emails"] = [{"seed": e.get("email"), "provider": e.get("provider"), "type": e.get("provider_type"),
                               "placement": e.get("placement_category"), "folder": e.get("placement_folder"),
                               "detected_at": e.get("detection_timestamp")}
                              for e in res.get("emails") or [] if isinstance(e, dict)]
        content = test.get("content_analysis") or {}
        if isinstance(content, dict) and content:
            item["content"] = {"grade": content.get("grade"), "score": content.get("overall_score"),
                               "max_score": content.get("max_score"), "cold_email_grade": content.get("cold_email_grade"),
                               "spam_risk": content.get("spam_risk_level"),
                               "issues": [i.get("title") for i in content.get("issues") or [] if isinstance(i, dict)][:10]}
        if item["method"] == "seed_list" and status == "pending_send":
            item["seed_list"], item["tracking_code"] = meta.get("seed_list") or [], meta.get("tracking_code") or ""
        sched = (v.get("schedule") or {}).get("meta")
        if sched:
            item["schedule"] = {"every": sched.get("every") or "", "status": sched.get("status") or "",
                                "next_run_at": sched.get("next_run_at") or "", **(sched.get("config") or {})}
        item["next_step"] = _test_step(item)
        return item

    def _normalize_monitor(self, b: dict) -> dict:
        meta, op = b.get("blacklist") or {}, b.get("op") or ""
        steps = {"add": "Monitored: Mailivery checks it against the major blacklists once a day. Read it with "
                        "email.blacklist_status; a watch on that call reports the day a listing shows up.",
                 "exists": "Already monitored by this workspace; nothing was charged.",
                 "remove": "Removed: no more checks. The period already paid is not refunded."}
        return {"domain": meta.get("domain") or "", "type": meta.get("type") or "", "action": op,
                "status": meta.get("status") or "", "charged_through": meta.get("charged_through") or "",
                "next_step": steps.get(op, "")}

    def _normalize_blacklists(self, b: dict) -> dict:
        checks = []
        for c in b.get("checks") or []:
            lists = [x for x in c.get("blacklists") or [] if isinstance(x, dict)] if isinstance(c, dict) else []
            if isinstance(c, dict):
                checks.append({"checked_at": c.get("created_at") or "", "detections": c.get("detections"),
                               "lists_checked": len(lists),
                               "listed_on": [str(x.get("name") or x.get("id")) for x in lists if x.get("detected")]})
        monitors = []
        for v in b.get("monitors") or []:
            meta, m = v["row"].get("meta") or {}, v.get("monitor") or {}
            impact = str(m.get("impact") or "").strip().lower() or None
            monitors.append({"domain": v["row"]["name"], "type": meta.get("type") or m.get("type") or "",
                             "status": meta.get("status") or "", "detections": m.get("detections"), "impact": impact,
                             "charged_through": meta.get("charged_through") or ""})
        detail = bool(b.get("domain"))
        if detail and monitors and checks:
            monitors[0]["listed_on"] = checks[0]["listed_on"]
        for m in monitors:
            m["next_step"] = _monitor_step(m, detail)
        if not monitors:
            step = ("No blacklist monitor yet: add your sending domain with email.blacklist_monitor, and its sending IP "
                    "if it has a dedicated one.")
        elif len(monitors) == 1:
            step = monitors[0]["next_step"]
        else:
            listed = [m["domain"] for m in monitors if m.get("detections")]
            step = (f"Listed now: {', '.join(listed)}. Pass domain for which lists flagged it." if listed
                    else "No monitored domain or IP was listed on the last check.")
        out = {"checks": checks} if detail else {}
        return {**out, "monitors": monitors, "count": len(monitors), "next_step": step}


def pause_campaign(campaign_id: str) -> bool:
    """Pause one warm-up at Mailivery, for the renewal sweep. True when it is paused (or already was)."""
    try:
        r = MailiveryAdapter(0)._mailivery("PATCH", f"/campaigns/{campaign_id}/pause-warmup")
    except httpx.HTTPError:
        return False
    return r.status_code < 400 or parse_json(r).get("code") == "CAMPAIGN_ALREADY_PAUSED"


def delete_monitor(monitor_id: str) -> bool:
    """Delete one blacklist monitor at Mailivery, for the renewal sweep. True when it is gone."""
    try:
        r = MailiveryAdapter(0)._mailivery("DELETE", f"/blacklists/{monitor_id}")
    except httpx.HTTPError:
        return False
    return r.status_code < 400 or r.status_code == 404


def disable_schedule(test_id: str, meta: dict) -> httpx.Response | None:
    """Send a repeating test's schedule back disabled. None when the schedule is unknown here."""
    if not meta.get("every") or not meta.get("config"):
        return None
    return MailiveryAdapter(0)._mailivery("POST", f"/inbox-placement-tests/{test_id}/schedule", json={
        "schedule_type": meta["every"], "schedule_config": meta["config"], "enabled": False})
