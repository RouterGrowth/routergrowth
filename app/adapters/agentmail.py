"""Live AgentMail adapter (2026-09-02): the send side of the loop. Inboxes
for agents: create one, send from it, read the replies.

  email.domain    → POST /v0/domains, GET /v0/domains/{id}, POST .../verify,
                    GET .../setup-link (Domain Connect one-click DNS)
  email.inbox     → POST /v0/inboxes (idempotent via client_id), only on a
                    domain the organization registered and verified with
                    email.domain; there is no shared-domain inbox (dropped
                    2026-09-08: an inbox needs a paid domain behind it).
                    With inbox_id + display_name instead of name + domain it
                    renames an inbox you own: PATCH /v0/inboxes/{inbox_id},
                    free (2026-09-09). The display name is the From name on
                    every email the inbox sends; AgentMail has no per-message
                    override, so rename the inbox, then send.
  email.inboxes   → no upstream call: the organization's inboxes and domains
                    from the registry, so an agent can find what it already
                    owns before creating or sending
  email.send      → POST /v0/inboxes/{inbox_id}/messages/send
                    or .../messages/{message_id}/reply when in_reply_to is set.
                    Optional attachments (2026-10-08, app/attachments.py):
                    inline data_base64 goes as `content`, a public https url
                    is handed to AgentMail to download (its request cap is
                    6 MB with inline content, about 30 MB by url)
  email.messages  → GET  /v0/inboxes/{inbox_id}/messages (a 200-char preview per
                    message) or, with message_id, GET .../messages/{message_id}
                    for one message in full: its text, or the HTML body read
                    as text when it has no text part (text_from_html), and
                    the links of the HTML body (app/html_text.py)
                    On an inbox warming up with Mailivery each listed row
                    says warmup true or false (2026-11-02): the tag sits at the
                    end of the signature, past the preview, so a listing reads
                    each message in full (free upstream). Null means the
                    message could not be read."""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx

from .. import attachments, bounces
from ..html_text import read_body
from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json, path_id

log = logging.getLogger(__name__)

API_BASE = "https://api.agentmail.to/v0"
TIMEOUT_S = 45
EMAIL_USD = 0.0
INBOX_USD = 0.0
DEFAULT_LIMIT = 20
SCAN_PAGE = 100
SCAN_PAGES = 10

ENDPOINTS: dict[str, list[str]] = {
    "email.domain": ["/pods", "/pods/{pod_id}/domains", "/domains", "/domains/{domain_id}",
                     "/domains/{domain_id}/verify", "/domains/{domain_id}/setup-link"],
    "email.inbox": ["/pods/{pod_id}/inboxes", "/inboxes", "/inboxes/{inbox_id}"],
    "email.inboxes": [],
    "email.send": ["/inboxes/{inbox_id}/messages/send", "/inboxes/{inbox_id}/messages/{message_id}/reply"],
    "email.messages": ["/inboxes/{inbox_id}/messages", "/inboxes/{inbox_id}/messages/{message_id}"],
}
VERIFIED: set[str] = {"email.domain", "email.inbox", "email.send", "email.messages"}
DOMAIN_USD = 0.0
RENEWAL_DAYS = 30
PRICING: dict[str, dict[str, int]] = {
    "email.domain": {"base": price(DOMAIN_USD), "per_result": 0},
    "email.inbox": {"base": price(INBOX_USD), "per_result": 0},
    "email.inboxes": {"base": 0, "per_result": 0},
    "email.send": {"base": price(EMAIL_USD), "per_result": 0},
    "email.messages": {"base": price(0.0), "per_result": 0},
}
_SLUG = re.compile(r"[^a-z0-9]+")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9-]+\.)+[a-z]{2,}$")
SHARED_DOMAIN = "agentmail.to"
ROOT_SPF = "v=spf1 include:amazonses.com ~all"
_SIGNED_TAG = r",\s*[A-Za-z0-9]{4}#%s[ \t\r]*$"
_SENT_WARMUP = re.compile(_SIGNED_TAG % "[A-Za-z0-9]{3,6}", re.M)
WARMUP_READERS = 5


def first_period() -> dict:
    """The rental clock a new domain or inbox starts with: its creation run pays the first month."""
    now = datetime.now(timezone.utc)
    return {"charged_through": (now + timedelta(days=RENEWAL_DAYS)).isoformat(), "last_charge_at": now.isoformat()}


def release(kind: str, external_id: str) -> bool:
    """Delete an inbox or a domain at AgentMail so it stops holding a plan
    slot. True when it is gone (a 404 means it already was)."""
    path = {"inbox": "inboxes", "domain": "domains"}[kind]
    try:
        r = httpx.delete(f"{API_BASE}/{path}/{external_id}",
                         headers={"Authorization": f"Bearer {get_settings().agentmail_api_key}"}, timeout=TIMEOUT_S)
    except httpx.HTTPError:
        return False
    return r.status_code < 400 or r.status_code == 404


def pod_client_id(organization_id: str) -> str:
    """The client_id of a workspace's pod: one pod per workspace, and asking twice gives the same one.
    A plain slug, like every AgentMail client_id."""
    return _SLUG.sub("-", f"rg-pod-{str(organization_id).lower()}").strip("-")[:64]


def ensure_pod(organization_id: str) -> str | None:
    """The workspace's own pod at AgentMail, created on first use. None when AgentMail does not answer
    with one: the caller then creates at the organization level, where everything lived before pods."""
    client_id = pod_client_id(organization_id)
    try:
        r = httpx.post(f"{API_BASE}/pods", json={"name": client_id, "client_id": client_id},
                       headers={"Authorization": f"Bearer {get_settings().agentmail_api_key}",
                                "Content-Type": "application/json"}, timeout=TIMEOUT_S)
    except httpx.HTTPError as e:
        log.warning("AgentMail pod for %s failed (%s); creating at the organization level", organization_id, type(e).__name__)
        return None
    body = parse_json(r)
    pod_id = str(body.get("pod_id") or "") if r.status_code < 400 and isinstance(body, dict) else ""
    if not pod_id:
        log.warning("AgentMail pod for %s answered %s; creating at the organization level", organization_id, r.status_code)
        return None
    return pod_id


def _in_pod(pod_id: str | None) -> str:
    """Base URL for a creation: inside the pod when there is one, the organization level otherwise."""
    return f"{API_BASE}/pods/{quote(str(pod_id), safe='')}" if pod_id else API_BASE


def org_prefix(organization_id: str) -> str:
    return "rg-" + _SLUG.sub("", str(organization_id).lower().removeprefix("org"))[:8]


def inbox_username(organization_id: str, name: str) -> str:
    """Username of a pre-2026-09-08 shared-domain inbox; kept for the ownership rule and the tests."""
    slug = _SLUG.sub("-", str(name or "main").lower()).strip("-")[:24] or "main"
    return f"{org_prefix(organization_id)}-{slug}"


def _attachment(item: dict) -> dict:
    """One normalized attachment (app/attachments.validate) in AgentMail's
    SendAttachment shape: base64 `content`, or a `url` it downloads itself."""
    out = {"filename": item["filename"], "content_type": item["content_type"], "content_disposition": "attachment"}
    if item.get("data_base64"):
        out["content"] = item["data_base64"]
    else:
        out["url"] = item["url"]
    return out


def _addresses(value) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(v).strip() for v in items if str(v).strip()]


def _senders(value) -> list[str]:
    """The `from` filter as distinct lowercase substrings, in the order given."""
    return list(dict.fromkeys(v.lower() for v in _addresses(value)))


def _is_sent(message: dict) -> bool:
    return "sent" in [str(x) for x in (message.get("labels") or [])]


def is_warmup_mail(text, sent: bool, filter_id: str) -> bool:
    """Whether a message's full text carries the warm-up network's signature
    tag. A received one must carry this inbox's own filter_id."""
    if not text:
        return False
    if sent:
        return bool(_SENT_WARMUP.search(text))
    tag = str(filter_id or "").lstrip("#")
    return bool(tag) and bool(re.search(_SIGNED_TAG % re.escape(tag), text, re.M))


def _message_after(value) -> str:
    """AgentMail expects UTC timestamps; don't forward Python's offset format.

    Truncate to milliseconds so polling can overlap slightly rather than
    rounding forward and skipping a message at the boundary.
    """
    try:
        if not isinstance(value, str) or "T" not in value:
            raise ValueError
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        raise err("invalid_request", "after must be an ISO 8601 timestamp with a timezone, e.g. 2026-09-14T19:27:56Z.")


def root_spf(domain: str) -> list[str] | None:
    """The v=spf1 records published on the domain itself; [] when there is
    none, None when DNS could not be read (then nothing is recommended, so a
    lookup failure can never lead to a second SPF record)."""
    import dns.exception
    import dns.resolver

    from .routergrowth import _resolver
    try:
        answers = _resolver().resolve(domain, "TXT")
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except dns.exception.DNSException:
        return None
    texts = ["".join(p.decode() if isinstance(p, bytes) else str(p) for p in rr.strings) for rr in answers]
    return [t for t in texts if t.lower().startswith("v=spf1")]


def _root_spf_record(domain: str, records: list[dict]) -> dict:
    """The root SPF record to add: AgentMail's own mechanisms (from its record
    on the bounce subdomain) with a soft ~all."""
    theirs = next((str(r.get("value") or "") for r in records
                   if str(r.get("value") or "").lower().startswith("v=spf1")), "")
    value = " ".join(theirs.split()[:-1] + ["~all"]) if theirs.split()[-1:] in (["-all"], ["~all"]) else ROOT_SPF
    return {"type": "TXT", "name": domain, "value": value, "priority": None, "status": "MISSING", "required": False,
            "reason": "Recommended, not needed to verify: SPF on the domain itself, which warm-up and deliverability "
                      "checkers look for. Add it once; a domain must never carry two v=spf1 records."}


def _withheld(resources, kind: str) -> int:
    """How many of this kind the workspace has that the caller may not use (a
    team member's allocations, executor.ResourceStore); 0 from a plain registry."""
    count = getattr(resources, "withheld", None)
    return count(kind) if count else 0


def _tagged(meta: dict, payload: dict) -> dict:
    """The registry row's meta with the call's client: a name sets it, an empty one removes it, and a call
    that passes none leaves whatever the row already carries."""
    if "client" not in payload or payload["client"] is None:
        return meta
    meta = {k: v for k, v in meta.items() if k != "client"}
    return {**meta, "client": payload["client"]} if payload["client"] else meta


def registry_listing(resources) -> dict:
    """The organization's domains and inboxes as recorded at creation time.
    Free and offline: the answer to "which inbox do I already have?" Shared by
    the email.inboxes capability and GET /v1/email/inboxes."""
    domains = [{"domain": d["name"], "domain_id": d["external_id"], "status": (d.get("meta") or {}).get("status") or "",
                "verified": (d.get("meta") or {}).get("status") == "VERIFIED",
                "client": (d.get("meta") or {}).get("client") or None,
                "paid_through": str((d.get("meta") or {}).get("charged_through") or "")[:10]}
               for d in (resources.list("domain") if resources else [])]
    of_domain = {d["domain"]: d["client"] for d in domains}
    inboxes = [{"inbox_id": i["external_id"], "address": i["name"], "domain": (i.get("meta") or {}).get("domain") or "",
                "display_name": (i.get("meta") or {}).get("display_name") or "",
                "client": (i.get("meta") or {}).get("client") or of_domain.get((i.get("meta") or {}).get("domain")) or None,
                "paid_through": str((i.get("meta") or {}).get("charged_through") or "")[:10]}
               for i in (resources.list("inbox") if resources else [])]
    withheld = _withheld(resources, "inbox")
    if not inboxes and withheld:
        step = (f"No inbox in this workspace is allocated to you ({withheld} belong to teammates): ask an admin to allocate "
                "one, or create your own with email.inbox.")
    elif not inboxes:
        if any(d["verified"] for d in domains):
            step = "No inbox yet: run email.inbox with name + one of the verified domains above."
        elif domains:
            step = "The domain is not verified yet: run email.domain again to check the DNS records, then email.inbox."
        else:
            step = "No domain yet: buy one with domain.register (or bring your own), verify it with email.domain, then create an inbox with email.inbox."
    else:
        step = ("Send from an inbox with email.send (inbox_id), read replies with email.messages. Each domain and inbox "
                "renews monthly from the balance on its paid_through date; delete one you no longer use with delete: true.")
    return {"inboxes": inboxes, "domains": domains, "count": len(inboxes), "next_step": step}


class AgentMailAdapter:
    provider_slug = "agentmail"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _org(self) -> str:
        org = (self.context or {}).get("organization_id")
        if not org:
            raise err("invalid_request", "email capabilities need an organization context.")
        return str(org)

    def _resources(self):
        return (self.context or {}).get("resources")

    def _owned_domain(self, domain: str) -> dict | None:
        res = self._resources()
        return res.get("domain", domain) if res else None

    def _pod(self) -> str | None:
        """The workspace's pod: the one its domains already sit in, else asked from AgentMail."""
        res = self._resources()
        domains = getattr(res, "everything", None) or getattr(res, "list", None)
        for row in (domains("domain") if domains else []):
            if (row.get("meta") or {}).get("pod_id"):
                return str(row["meta"]["pod_id"])
        return ensure_pod(self._org())

    def _own_inbox(self, inbox_id: str) -> str:
        inbox = path_id(inbox_id, "inbox_id").lower()
        if inbox.startswith(org_prefix(self._org()) + "-"):
            return inbox
        res = self._resources()
        if res and (res.get("inbox", inbox) or res.find_by_external_id("inbox", inbox)):
            return inbox
        raise err("forbidden", "inbox_id does not belong to this organization; create one with email.inbox.")

    @staticmethod
    def _clean_domain(value) -> str:
        d = str(value or "").strip().lower()
        for prefix in ("https://", "http://"):
            d = d.removeprefix(prefix)
        return d.removeprefix("www.").split("/")[0]

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"agentmail does not serve {capability}.")
        self._org()
        if capability in ("email.domain", "email.inbox") and payload.get("client") is not None:
            from .. import clients
            payload = {**payload, "client": clients.norm(payload["client"])}
        if capability == "email.domain":
            domain = self._clean_domain(payload.get("domain"))
            if not _DOMAIN.match(domain):
                raise err("invalid_request", "domain must be a domain name you own, e.g. mail.example.com.")
            if domain.endswith(SHARED_DOMAIN):
                raise err("invalid_request", f"{SHARED_DOMAIN} is the provider's own domain; bring a domain you own.")
            if payload.get("delete"):
                owned = self._owned_domain(domain)
                if not owned:
                    raise err("forbidden", f"{domain} is not registered to this organization; email.inboxes lists your domains.")
                res = self._resources()
                left = [i["name"] for i in (getattr(res, "everything", res.list)("inbox") if res else [])
                        if (i.get("meta") or {}).get("domain") == domain]
                if left:
                    raise err("invalid_request", f"{domain} still has inboxes ({', '.join(sorted(left))}); "
                                                 "delete them first with email.inbox (inbox_id + delete).")
                return {"domain": domain, "_op": "delete", "_external_id": owned["external_id"]}
            return {**payload, "domain": domain}
        if capability == "email.inboxes":
            return payload
        if capability == "email.inbox":
            if payload.get("inbox_id") and payload.get("delete"):
                return {"inbox_id": self._own_inbox(payload["inbox_id"]), "_op": "delete"}
            if payload.get("inbox_id") and not payload.get("name"):
                inbox_id = self._own_inbox(payload["inbox_id"])
                display_name = str(payload.get("display_name") or "").strip()
                if not display_name:
                    raise err("invalid_request", "display_name is required to rename an inbox (inbox_id + display_name); "
                                                 "to create one pass name + domain instead.")
                return {"inbox_id": inbox_id, "display_name": display_name[:80], "_op": "rename"}
            domain = self._clean_domain(payload.get("domain"))
            if not domain:
                raise err("invalid_request", "domain is required: an inbox lives on a domain you verified with email.domain "
                                             "(buy one with domain.register if you have none). Run email.inboxes to see your domains.")
            if domain.endswith(SHARED_DOMAIN):
                raise err("invalid_request", f"Inboxes on {SHARED_DOMAIN} are no longer created; use a domain you verified with email.domain.")
            owned = self._owned_domain(domain)
            if not owned:
                raise err("forbidden", f"{domain} is not registered to this organization; add it with email.domain first.")
            if (owned.get("meta") or {}).get("status") != "VERIFIED":
                raise err("invalid_request", f"{domain} is not verified yet; run email.domain again to check the DNS records.")
            username = _SLUG.sub("-", str(payload.get("name") or "").lower()).strip("-")[:32]
            if not username:
                raise err("invalid_request", "name is required: the address's local part, e.g. \"alex\".")
            return {**payload, "domain": domain, "name": username}
        payload = {**payload, "inbox_id": self._own_inbox(payload.get("inbox_id") or "")}
        if capability == "email.messages" and not payload.get("message_id") and payload.get("after") is not None:
            payload["after"] = _message_after(payload["after"])
        if capability == "email.send":
            to = _addresses(payload.get("to"))
            if not to or not all(_EMAIL.match(a) for a in to):
                raise err("invalid_request", "to must be one or more valid email addresses.")
            if len(to) > 50:
                raise err("invalid_request", "to is capped at 50 recipients per send.")
            if not str(payload.get("subject") or "").strip() and not payload.get("in_reply_to"):
                raise err("invalid_request", "subject is required for a new message.")
            if not (str(payload.get("text") or "").strip() or str(payload.get("html") or "").strip()):
                raise err("invalid_request", "text or html body is required.")
            if payload.get("in_reply_to"):
                payload["in_reply_to"] = path_id(payload["in_reply_to"], "in_reply_to")
            payload["attachments"] = attachments.validate(payload.get("attachments"))
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        if payload.get("_op") in ("rename", "delete"):
            return Quote(price_micro=0)
        return Quote(price_micro=PRICING[capability]["base"])

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {get_settings().agentmail_api_key}", "Content-Type": "application/json"}

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if payload.get("_op") == "delete":
                return self._execute_delete(capability, payload, started)
            if capability == "email.domain":
                return self._execute_domain(payload, started)
            if capability == "email.inboxes":
                return RawProviderResponse(200, registry_listing(self._resources()), int((time.monotonic() - started) * 1000))
            if capability == "email.inbox" and payload.get("_op") == "rename":
                return self._execute_rename(payload, started)
            if capability == "email.inbox":
                username = payload["name"]
                client_id = _SLUG.sub("-", f"{org_prefix(self._org())}-{username}-at-{payload['domain']}")[:64]
                body = {"username": username, "client_id": client_id, "domain": payload["domain"],
                        "metadata": {"organization_id": self._org(), "source": "routergrowth"}}
                if payload.get("display_name"):
                    body["display_name"] = str(payload["display_name"])[:80]
                pod = ((self._owned_domain(payload["domain"]) or {}).get("meta") or {}).get("pod_id")
                r = httpx.post(f"{_in_pod(pod)}/inboxes", json=body, headers=self._headers(), timeout=TIMEOUT_S)
                out = parse_json(r)
                res = self._resources()
                if r.status_code < 400 and out.get("inbox_id") and res:
                    address = str(out.get("email") or out["inbox_id"]).lower()
                    known = res.get("inbox", address)
                    out["_existed"] = bool(known)
                    clock = (known or {}).get("meta") or first_period()
                    res.put("inbox", address, str(out["inbox_id"]).lower(),
                            _tagged({**clock, "domain": payload.get("domain"),
                                     "display_name": out.get("display_name") or "",
                                     **({"pod_id": str(pod)} if pod else {})}, payload))
                return RawProviderResponse(r.status_code, out, int((time.monotonic() - started) * 1000))
            elif capability == "email.send":
                inbox = payload["inbox_id"]
                body = {"to": _addresses(payload["to"])}
                for k in ("cc", "bcc", "reply_to"):
                    if payload.get(k):
                        body[k] = _addresses(payload[k])
                if payload.get("text"):
                    body["text"] = str(payload["text"])
                if payload.get("html"):
                    body["html"] = str(payload["html"])
                if payload.get("unsubscribe_url"):
                    body["headers"] = {"List-Unsubscribe": f"<{payload['unsubscribe_url']}>"}
                if payload.get("attachments"):
                    body["attachments"] = [_attachment(a) for a in payload["attachments"]]
                if payload.get("in_reply_to"):
                    path = f"/inboxes/{inbox}/messages/{payload['in_reply_to']}/reply"
                else:
                    body["subject"] = str(payload["subject"])[:300]
                    path = f"/inboxes/{inbox}/messages/send"
                r = httpx.post(f"{API_BASE}{path}", json=body, headers=self._headers(), timeout=TIMEOUT_S)
            elif payload.get("message_id"):
                r = httpx.get(f"{API_BASE}/inboxes/{payload['inbox_id']}/messages/{str(payload['message_id']).strip()}",
                              headers=self._headers(), timeout=TIMEOUT_S)
                out = parse_json(r)
                if r.status_code < 400 and isinstance(out, dict):
                    tag = self._warmup_tag(payload["inbox_id"])
                    marks = {} if tag is None else {out.get("message_id"): is_warmup_mail(out.get("text"), _is_sent(out), tag)}
                    out = {"messages": [out], "count": 1, "_single": True, "_warmup": marks}
                return RawProviderResponse(r.status_code, out, int((time.monotonic() - started) * 1000))
            else:
                params: dict = {"limit": max(1, min(int(payload.get("limit") or DEFAULT_LIMIT), 100))}
                if payload.get("after"):
                    params["after"] = _message_after(payload["after"])
                if payload.get("labels"):
                    params["labels"] = _addresses(payload["labels"])
                senders = _senders(payload.get("from"))
                if len(senders) > 1:
                    status, out = self._list_from_any(payload["inbox_id"], params, senders)
                else:
                    if senders:
                        params["from"] = _addresses(payload["from"])[:1]
                    r = httpx.get(f"{API_BASE}/inboxes/{payload['inbox_id']}/messages", params=params,
                                  headers=self._headers(), timeout=TIMEOUT_S)
                    status, out = r.status_code, parse_json(r)
                if status < 400:
                    out = self._mark_warmup(payload["inbox_id"], out)
                    if isinstance(out, dict) and (senders or payload.get("labels") or payload.get("after")):
                        out.setdefault("_filtered", True)
                return RawProviderResponse(status, out, int((time.monotonic() - started) * 1000))
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "agentmail timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(r.status_code, parse_json(r), int((time.monotonic() - started) * 1000))

    def _list_from_any(self, inbox: str, params: dict, senders: list[str]) -> tuple[int, dict]:
        """The newest `limit` messages whose sender contains ANY of `senders`.
        AgentMail's own `from` filter wants every value to match, so the inbox
        is listed without it (labels and after still apply upstream), a page of
        SCAN_PAGE at a time, and the sender is matched here. The scan stops at
        the limit, at the end of the listing or after SCAN_PAGES pages.
        next_page_token always points right after the last message looked at,
        so nothing that matches is skipped by following it."""
        limit, url = params["limit"], f"{API_BASE}/inboxes/{inbox}/messages"
        rows: list[dict] = []
        token, scanned, pages = "", 0, 0
        while True:
            page_params = {**params, "limit": SCAN_PAGE, **({"page_token": token} if token else {})}
            r = httpx.get(url, params=page_params, headers=self._headers(), timeout=TIMEOUT_S)
            body = parse_json(r)
            if r.status_code >= 400 or not isinstance(body, dict):
                return r.status_code, body
            page = body.get("messages") or []
            next_token = str(body.get("next_page_token") or "")
            pages += 1
            for i, m in enumerate(page):
                scanned += 1
                if isinstance(m, dict) and any(s in str(m.get("from") or "").lower() for s in senders):
                    rows.append(m)
                if len(rows) == limit and i + 1 < len(page):
                    cut = httpx.get(url, params={**page_params, "limit": i + 1}, headers=self._headers(), timeout=TIMEOUT_S)
                    next_token = str(parse_json(cut).get("next_page_token") or "") if cut.status_code < 400 else ""
                    break
            if len(rows) >= limit or not next_token or pages >= SCAN_PAGES:
                break
            token = next_token
        return 200, {"messages": rows, "count": len(rows), "next_page_token": next_token, "_filtered": True,
                     "_scan": {"scanned": scanned, "stopped_early": len(rows) < limit and bool(next_token)}}

    def _warmup_tag(self, inbox: str) -> str | None:
        """The inbox's warm-up filter_id ("" when its row has none), None when it is not warming."""
        res = self._resources()
        row = res.for_provider("mailivery").get("warmup", inbox) if res else None
        return None if row is None else str((row.get("meta") or {}).get("filter_id") or "")

    def _mark_warmup(self, inbox: str, body: dict) -> dict:
        tag = self._warmup_tag(inbox)
        rows = [m for m in body.get("messages") or [] if isinstance(m, dict) and m.get("message_id")]
        if tag is None or not rows:
            return body

        def mark(m: dict) -> bool | None:
            try:
                r = httpx.get(f"{API_BASE}/inboxes/{inbox}/messages/{quote(str(m['message_id']), safe='@')}",
                              headers=self._headers(), timeout=TIMEOUT_S)
            except httpx.HTTPError:
                return None
            return is_warmup_mail(parse_json(r).get("text"), _is_sent(m), tag) if r.status_code < 400 else None

        with ThreadPoolExecutor(WARMUP_READERS) as pool:
            marks = list(pool.map(mark, rows))
        return {**body, "_warmup": {m["message_id"]: v for m, v in zip(rows, marks)}}

    def _execute_delete(self, capability: str, payload: dict, started: float) -> RawProviderResponse:
        res = self._resources()
        if capability == "email.domain":
            kind, external_id, name = "domain", payload["_external_id"], payload["domain"]
        else:
            row = (res.get("inbox", payload["inbox_id"]) or res.find_by_external_id("inbox", payload["inbox_id"])) if res else None
            kind, external_id, name = "inbox", (row or {}).get("external_id") or payload["inbox_id"], (row or {}).get("name")
        if not release(kind, external_id):
            return RawProviderResponse(502, {"error": f"agentmail could not delete the {kind}; try again"},
                                       int((time.monotonic() - started) * 1000))
        if res and name:
            res.delete(kind, name)
        return RawProviderResponse(200, {"_deleted": kind, "domain": payload.get("domain"), "inbox_id": payload.get("inbox_id")},
                                   int((time.monotonic() - started) * 1000))

    def _execute_rename(self, payload: dict, started: float) -> RawProviderResponse:
        r = httpx.patch(f"{API_BASE}/inboxes/{payload['inbox_id']}", json={"display_name": payload["display_name"]},
                        headers=self._headers(), timeout=TIMEOUT_S)
        out = parse_json(r)
        if r.status_code < 400 and out.get("inbox_id"):
            out["_renamed"] = True
            res = self._resources()
            address = str(out.get("email") or out["inbox_id"]).lower()
            row = (res.get("inbox", address) or res.find_by_external_id("inbox", payload["inbox_id"])) if res else None
            if row:
                res.put("inbox", row["name"], row["external_id"],
                        {**(row.get("meta") or {}), "display_name": out.get("display_name") or payload["display_name"]})
        return RawProviderResponse(r.status_code, out, int((time.monotonic() - started) * 1000))

    def _execute_domain(self, payload: dict, started: float) -> RawProviderResponse:
        """Create the domain once, then on every later call refresh its status,
        trigger a verification when records look published, and fetch the
        one-click setup link while it is still unverified."""
        domain = payload["domain"]
        res = self._resources()
        owned = self._owned_domain(domain)
        created, pod = False, None
        if owned:
            r = httpx.get(f"{API_BASE}/domains/{owned['external_id']}", headers=self._headers(), timeout=TIMEOUT_S)
            body = parse_json(r)
            if r.status_code < 400 and body.get("status") not in ("VERIFIED",) and body.get("records"):
                if any(rec.get("status") == "VALID" for rec in body["records"] if isinstance(rec, dict)):
                    httpx.post(f"{API_BASE}/domains/{owned['external_id']}/verify", headers=self._headers(), timeout=TIMEOUT_S)
                    r = httpx.get(f"{API_BASE}/domains/{owned['external_id']}", headers=self._headers(), timeout=TIMEOUT_S)
                    body = parse_json(r)
        else:
            pod = self._pod()
            r = httpx.post(f"{_in_pod(pod)}/domains", json={"domain": domain, "feedback_enabled": True,
                                                            "tracking_enabled": bool(payload.get("tracking"))},
                           headers=self._headers(), timeout=TIMEOUT_S)
            body = parse_json(r)
            created = r.status_code < 400 and bool(body.get("domain_id"))
        if r.status_code >= 400:
            return RawProviderResponse(r.status_code, body, int((time.monotonic() - started) * 1000))
        setup = {}
        if body.get("status") != "VERIFIED" and body.get("domain_id"):
            try:
                setup = parse_json(httpx.get(f"{API_BASE}/domains/{body['domain_id']}/setup-link",
                                             headers=self._headers(), timeout=TIMEOUT_S))
            except httpx.HTTPError:
                setup = {}
        if res and body.get("domain_id"):
            clock = first_period() if created else dict((owned or {}).get("meta") or {})
            if created and pod:
                clock["pod_id"] = pod
            res.put("domain", domain, str(body["domain_id"]),
                    _tagged({**clock, "status": body.get("status"), "tracking": bool(payload.get("tracking"))}, payload))
        return RawProviderResponse(200, {**body, "_created": created, "_setup": setup, "_root_spf": root_spf(domain)},
                                   int((time.monotonic() - started) * 1000))

    @staticmethod
    def _created_now(body: dict) -> bool:
        """New inbox → billable. The registry is the authority when present;
        the creation timestamp is the fallback for callers without one."""
        if body.get("_renamed"):
            return False
        if "_existed" in body:
            return not body["_existed"]
        raw = str(body.get("created_at") or "")
        try:
            created = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return True
        return datetime.now(timezone.utc) - created < timedelta(minutes=2)

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = str(body.get("message") or body.get("error") or body.get("detail") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="agentmail timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="agentmail rate limit (plan cap)")
        if code == 403 and body.get("code") == "limit_exceeded":
            return Outcome("provider_error", billable=False,
                           detail=f"agentmail plan limit: {str(body.get('fix') or body.get('message') or '')[:180]}")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail="agentmail rejected the platform credentials")
        if code == 402:
            return Outcome("provider_error", billable=False, detail="agentmail plan limit reached")
        if code == 404:
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "inbox or message not found")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"agentmail HTTP {code}: {detail}")
        if body.get("_deleted"):
            return Outcome("succeeded", billable=False, detail="deleted")
        if capability == "email.inboxes":
            return Outcome("succeeded", billable=False, detail="" if body.get("inboxes") else "no inbox yet")
        if capability == "email.domain":
            if body.get("domain_id"):
                return Outcome("succeeded", billable=bool(body.get("_created")),
                               detail="" if body.get("_created") else "status check")
            return Outcome("provider_error", billable=False, detail="agentmail returned no domain")
        if capability == "email.inbox":
            if body.get("inbox_id"):
                if body.get("_renamed"):
                    return Outcome("succeeded", billable=False, detail="renamed")
                return Outcome("succeeded", billable=self._created_now(body), detail="" if self._created_now(body) else "existing inbox")
            return Outcome("provider_error", billable=False, detail="agentmail returned no inbox")
        if capability == "email.send":
            return Outcome("succeeded", billable=True) if body.get("message_id") else Outcome(
                "provider_error", billable=False, detail="agentmail returned no message id")
        msgs = body.get("messages")
        if isinstance(msgs, list) and msgs:
            return Outcome("succeeded", billable=True)
        scan = body.get("_scan") or {}
        if scan.get("stopped_early"):
            detail = (f"no message from any of these senders in the newest {scan.get('scanned')} messages of this inbox; "
                      "older mail was not read. Add labels, or pass one sender at a time, to reach it.")
        elif body.get("_filtered"):
            detail = "no messages in this inbox match these filters (from, labels, after)"
        else:
            detail = "no messages in this inbox yet"
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail)

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if response.status_code >= 400 or response.payload.get("_deleted"):
            return 0, "estimated"
        if capability == "email.send":
            return round(EMAIL_USD * max(1, len(_addresses(payload.get("to")))) * 1_000_000), "estimated"
        if capability == "email.inbox":
            return (round(INBOX_USD * 1_000_000) if self._created_now(response.payload) else 0), "estimated"
        if capability == "email.domain":
            return (round(DOMAIN_USD * 1_000_000) if response.payload.get("_created") else 0), "estimated"
        return 0, "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if b.get("_deleted") == "domain":
            return {"domain": b.get("domain") or "", "deleted": True,
                    "next_step": "Deleted: the domain no longer renews and can no longer send. Add it again with email.domain."}
        if b.get("_deleted") == "inbox":
            return {"inbox_id": b.get("inbox_id") or "", "deleted": True,
                    "next_step": "Deleted: the inbox no longer renews, sends or receives. Mail sent to it now bounces."}
        if capability == "email.domain":
            records =[{"type": r.get("type"), "name": r.get("name"), "value": r.get("value"),
                        "priority": r.get("priority"), "status": r.get("status"), "reason": r.get("reason"), "required": True}
                       for r in (b.get("records") or []) if isinstance(r, dict)]
            required = list(records)
            found = b.get("_root_spf")
            domain = b.get("domain") or ""
            if found == [] and domain:
                records.append(_root_spf_record(domain, required))
            setup = b.get("_setup") or {}
            status = b.get("status") or ""
            if status == "VERIFIED":
                next_step = "Verified. Create inboxes on it with email.inbox (name + domain) and send."
                if found == [] and domain:
                    next_step += (" Also add the root SPF record listed below (recommended): mail already passes SPF "
                                  "through mail." + domain + ", but warm-up health checks look for SPF on the domain itself.")
            elif required and all(r.get("status") == "VALID" for r in required):
                next_step = "Every record resolves; the provider is verifying the domain (a few minutes). Run email.domain again to check."
            elif setup.get("supported") and setup.get("url"):
                next_step = "Open setup_url: the domain owner signs in at the DNS provider and approves the records in one click, then run email.domain again."
            else:
                next_step = "Add the DNS records below at the domain's DNS provider, wait for propagation, then run email.domain again."
            return {"domain_id": b.get("domain_id") or "", "domain": b.get("domain") or "", "status": status,
                    "created": bool(b.get("_created")), "records": records,
                    "root_spf": {"checked": found is not None, "present": bool(found), "records": found or []},
                    "setup_url": setup.get("url") or "", "setup_provider": setup.get("provider_name") or "",
                    "conflicting_provider": setup.get("conflicting_provider") or "",
                    "tracking_enabled": b.get("tracking_enabled"), "next_step": next_step}
        if capability == "email.inboxes":
            return b
        if capability == "email.inbox":
            return {"inbox_id": b.get("inbox_id") or "", "address": b.get("email") or b.get("inbox_id") or "",
                    "display_name": b.get("display_name") or "", "created_at": b.get("created_at") or "",
                    "created": self._created_now(b), "renamed": bool(b.get("_renamed"))}
        if capability == "email.send":
            return {"message_id": b.get("message_id") or "", "thread_id": b.get("thread_id") or "",
                    "attachments": [{"filename": a.get("filename") or "", "content_type": a.get("content_type") or "",
                                     "size_bytes": a.get("size") or a.get("size_bytes") or 0}
                                    for a in (b.get("attachments") or []) if isinstance(a, dict)],
                    "note": "Delivery events (delivered, bounced, opened) surface as labels on email.messages."}
        rows = []
        for m in b.get("messages") or []:
            if not isinstance(m, dict):
                continue
            labels = [str(x) for x in (m.get("labels") or [])]
            sent = "sent" in labels
            auto = not sent and bounces.is_auto_reply(m.get("from"), m.get("subject"),
                                                      m.get("text") or m.get("preview"))
            row = {
                "message_id": m.get("message_id") or "", "thread_id": m.get("thread_id") or "",
                "from": m.get("from") or "", "to": m.get("to") or [], "subject": m.get("subject") or "",
                "preview": str(m.get("preview") or m.get("text") or "")[:500],
                "labels": labels, "received_at": m.get("timestamp") or "",
                "direction": "sent" if sent else "received",
                "bounced": "bounced" in labels and not auto,
                "auto_reply": auto,
                "warmup": (b.get("_warmup") or {}).get(m.get("message_id"), False),
            }
            if b.get("_single"):
                row.update(read_body(m.get("text"), m.get("html")))
                row["html"] = bool(m.get("html"))
                row["preview"] = row["preview"] or row["text"][:200]
            rows.append(row)
        out = {"messages": rows, "count": b.get("count", len(rows)), "next_page_token": b.get("next_page_token") or "",
               "provider_items": len(rows)}
        if (b.get("_scan") or {}).get("stopped_early"):
            out["note"] = (f"Several from values are matched against the newest {b['_scan'].get('scanned')} messages of the inbox; "
                           "older mail was not read. Add labels, or pass one sender at a time, to reach it.")
        return out
