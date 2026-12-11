"""Live Unipile adapter (2026-09-04): LinkedIn outbound through the customer's
own LinkedIn account. Unipile hosts the sign-in, keeps the session and speaks
LinkedIn's private API; RouterGrowth never sees the credentials.

  linkedin.accounts  → GET  /accounts/{id} per connected account: every
                       LinkedIn account the workspace has, with live status
                       and the profile behind it. Free; run it first. With
                       inmail_credits it also reads GET /linkedin/inmail_balance
                       per connected account: the InMail credits left in each
                       LinkedIn product.
  linkedin.account   → POST /hosted/accounts/link (a connect or reconnect
                       link), GET /accounts (match the org's accounts by
                       name), GET /accounts/{id} (status). Without a name it
                       reports the account(s) already connected instead of
                       minting a link for "main".
  linkedin.profile   → GET  /users/{identifier}?account_id=
  linkedin.search    → POST /linkedin/search?account_id=  (classic or Sales
                       Navigator people search; location, company, industry
                       and school names resolve to LinkedIn parameter ids via
                       GET /linkedin/search/parameters, sent as numeric
                       strings: a flat list on classic, {include} on Sales
                       Navigator; a name with no match is dropped and named
                       in the result's note)
  linkedin.invite    → POST /users/invite  (connection request, 200-char note; 300 with Premium)
  linkedin.invitations_sent → GET /users/invite/sent?account_id=  (the pending
                       invitations, paged, counted since 00:00 UTC and over
                       7 days against the caps: the headroom check a send
                       gate runs first. Free.)
  linkedin.message   → POST /chats (new conversation, InMail optional) or
                       POST /chats/{chat_id}/messages (reply in a thread). api
                       picks the LinkedIn product a new conversation goes
                       through (classic, recruiter, sales_navigator): each has
                       its own InMail credits and its own id for a member,
                       read from GET /users/{id}?linkedin_api=
  linkedin.messages  → GET  /chats?account_id=  and GET /chats/{chat_id}/messages
  linkedin.comment   → GET  /posts/{post_id}?account_id=  (the post's social_id,
                       its author and whether comments are open), then
                       POST /posts/{social_id}/comments (a comment on the post,
                       or a reply to one of its comments with comment_id). The
                       post comes as its URL, its urn or its activity id;
                       comments are only addressable by social_id.
  linkedin.post      → POST /posts (multipart: text, an optional link shown
                       as a preview card, optional images or a document).
                       With as_company it publishes as a company page the
                       account administers: a numeric organization id goes
                       straight through, a page URL or slug is resolved with
                       GET /linkedin/company/{identifier}. The new post is
                       then read back (GET /posts/{post_id}) for its public
                       link; a read that fails never fails the post."""

import concurrent.futures
import hashlib
import hmac
import html
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from .. import attachments, entities, pacing
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json, path_id
from .links import email_in, own_links

TIMEOUT_S = 60
ACCOUNT_USD = 0.0
ACTION_USD = 0.0
DEFAULT_LIMIT = 20
MAX_NOTE = 300
MAX_NOTE_FREE = 200
INVITE_PACING = ("LinkedIn paused invitations from this account for now: a burst of sends trips it, and a freshly connected "
                 "account sooner. Wait a few hours, then send a few at a time, minutes apart, after checking "
                 "linkedin.invitations_sent.")
NOTE_QUOTA_FREE = 5
INVITE_NOTE_QUOTA = ("This account has no Premium, and LinkedIn allows about 5 invitations with a note a month on a free "
                     "account (about 150 a week without one): once those are used, every invitation that carries a note "
                     "is refused, from the API and the LinkedIn app alike. Send again without `message`, the invitation "
                     "goes through; keep notes for a Premium account.")
DAILY_INVITES = max(pacing.RULES["linkedin.invite"]["per_day"])
WEEKLY_INVITES = 200
MAX_COMMENT = 1250
MAX_POST = 3000
SENT_PAGE = 100
SENT_PAGES = 10
FILTER_TYPES = {"location": "LOCATION", "company": "COMPANY", "industry": "INDUSTRY", "school": "SCHOOL"}
MESSAGE_APIS = {"classic": ("Premium", ("ACo", "ADo")), "recruiter": ("Recruiter", ("AE",)),
                "sales_navigator": ("Sales Navigator", ("ACw",))}
INMAIL_CREDITS = ("Each LinkedIn product has its own InMail credits: run linkedin.accounts with inmail_credits:true to read "
                  "the balance per product, then pass api (classic, recruiter or sales_navigator) on linkedin.message to "
                  "send through the one this account has.")
KIND = "linkedin_account"
INSTAGRAM_KIND = "instagram_account"
WHATSAPP_KIND = "whatsapp_account"
GMAIL_KIND = "gmail_account"
KINDS = (KIND, INSTAGRAM_KIND, WHATSAPP_KIND, GMAIL_KIND)
PENDING = "pending:"
DISCONNECTED = "DISCONNECTED"
DROPPED = "CREDENTIALS"
RECONNECT_BILLING = "Reconnecting does not charge again inside the paid month; once that month has ended, the next one starts at sign-in."
RENEWAL_DAYS = 30
PROFILE_WITHOUT_ACCOUNT = (" To read a profile without connecting an account, run person.enrich with the same "
                           "profile_url instead: it needs no LinkedIn sign-in and does not use your account.")
LINK_TTL = timedelta(hours=24)

ENDPOINTS: dict[str, list[str]] = {
    "linkedin.accounts": ["/accounts/{account_id}", "/linkedin/inmail_balance"],
    "linkedin.account": ["/hosted/accounts/link", "/accounts", "/accounts/{account_id}"],
    "linkedin.profile": ["/users/{identifier}"],
    "linkedin.search": ["/linkedin/search", "/linkedin/search/parameters"],
    "linkedin.invite": ["/users/invite", "/users/{identifier}"],
    "linkedin.invitations_sent": ["/users/invite/sent"],
    "linkedin.message": ["/chats", "/chats/{chat_id}", "/chats/{chat_id}/messages", "/users/{identifier}"],
    "linkedin.messages": ["/chats", "/chats/{chat_id}", "/chats/{chat_id}/messages"],
    "linkedin.comment": ["/posts/{post_id}", "/posts/{post_id}/comments"],
    "linkedin.post": ["/posts", "/posts/{post_id}", "/linkedin/company/{identifier}"],
    "instagram.accounts": ["/accounts/{account_id}"],
    "instagram.account": ["/hosted/accounts/link", "/accounts", "/accounts/{account_id}"],
    "instagram.profile": ["/users/{identifier}"],
    "instagram.message": ["/chats", "/chats/{chat_id}", "/chats/{chat_id}/messages", "/users/{identifier}"],
    "instagram.messages": ["/chats", "/chats/{chat_id}", "/chats/{chat_id}/messages"],
    "whatsapp.accounts": ["/accounts/{account_id}"],
    "whatsapp.account": ["/hosted/accounts/link", "/accounts", "/accounts/{account_id}"],
    "whatsapp.profile": ["/users/{identifier}"],
    "whatsapp.message": ["/chats", "/chats/{chat_id}", "/chats/{chat_id}/messages"],
    "whatsapp.messages": ["/chats", "/chats/{chat_id}", "/chats/{chat_id}/messages"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {
    "linkedin.accounts": {"base": 0, "per_result": 0},
    "linkedin.account": {"base": 0, "per_result": 0},
    "linkedin.profile": {"base": price(0.0), "per_result": 0},
    "linkedin.search": {"base": price(0.0), "per_result": 0},
    "linkedin.invite": {"base": price(ACTION_USD), "per_result": 0},
    "linkedin.invitations_sent": {"base": 0, "per_result": 0},
    "linkedin.message": {"base": price(ACTION_USD), "per_result": 0},
    "linkedin.messages": {"base": price(0.0), "per_result": 0},
    "linkedin.comment": {"base": price(ACTION_USD), "per_result": 0},
    "linkedin.post": {"base": price(ACTION_USD), "per_result": 0},
    "instagram.accounts": {"base": 0, "per_result": 0},
    "instagram.account": {"base": 0, "per_result": 0},
    "instagram.profile": {"base": price(0.0), "per_result": 0},
    "instagram.message": {"base": price(ACTION_USD), "per_result": 0},
    "instagram.messages": {"base": price(0.0), "per_result": 0},
    "whatsapp.accounts": {"base": 0, "per_result": 0},
    "whatsapp.account": {"base": 0, "per_result": 0},
    "whatsapp.profile": {"base": price(0.0), "per_result": 0},
    "whatsapp.message": {"base": price(ACTION_USD), "per_result": 0},
    "whatsapp.messages": {"base": price(0.0), "per_result": 0},
}

_SLUG = re.compile(r"[^a-z0-9]+")
_PROFILE_URL = re.compile(r"linkedin\.com/in/([^/?#]+)", re.IGNORECASE)
_IG_URL = re.compile(r"instagram\.com/([^/?#]+)", re.IGNORECASE)
_COMPANY_URL = re.compile(r"linkedin\.com/(?:company|showcase|school)/([^/?#]+)", re.IGNORECASE)
_LINK = re.compile(r"^https?://\S+$", re.IGNORECASE)
_POST = re.compile(r"(?:urn:li:)?(activity|ugcpost|share)[-:](\d{10,25})", re.IGNORECASE)
_AGO = re.compile(r"(\d+|an?|one)\s*(minute|min|hour|hr|day|week|wk|month|mo|year|yr)s?\b", re.IGNORECASE)
_AGO_UNITS = {"minute": timedelta(minutes=1), "min": timedelta(minutes=1), "hour": timedelta(hours=1), "hr": timedelta(hours=1),
              "day": timedelta(days=1), "week": timedelta(weeks=1), "wk": timedelta(weeks=1),
              "month": timedelta(days=30), "mo": timedelta(days=30), "year": timedelta(days=365), "yr": timedelta(days=365)}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DEGREE = {"FIRST_DEGREE": 1, "SECOND_DEGREE": 2, "THIRD_DEGREE": 3, "DISTANCE_1": 1, "DISTANCE_2": 2, "DISTANCE_3": 3}
LIMITS_NOTE = (f"RouterGrowth sends at most {DAILY_INVITES} invitations a day per account (fewer in the first week after "
               "connecting), 60 s apart: a send past that is blocked with paced and retry_after. LinkedIn restricts "
               "accounts that fire actions at fixed intervals, and a free account also gets only about 5 invitations "
               "with a note a month: after those, send without `message`.")
_COMMENTS = pacing.RULES["linkedin.comment"]
COMMENT_NOTE = (f"RouterGrowth posts at most {max(_COMMENTS['per_day'])} comments a day per account "
                f"({_COMMENTS['per_day'][0]} in the first week after connecting), {_COMMENTS['gap_seconds'] // 60} "
                "minutes apart, and one comment per post: answer a reply with comment_id. The comment is public under "
                "your name; LinkedIn restricts accounts that comment in bursts or paste the same text.")
_POSTS = pacing.RULES["linkedin.post"]
POST_NOTE = (f"RouterGrowth publishes at most {max(_POSTS['per_day'])} posts a day per account "
             f"({_POSTS['per_day'][0]} in the first week after connecting), {_POSTS['gap_seconds'] // 60} minutes apart. "
             "The post is public under your name, or under the company page's with as_company; LinkedIn restricts "
             "accounts that publish in bursts or repeat the same text.")
IG_LIMITS_NOTE = ("Instagram tolerates about 100 actions a day and 10 an hour per account, spaced at random inside working "
                  "hours; a new or quiet account starts lower. A first message to someone who does not follow the account "
                  "lands in their requests folder. Replies to inbound messages are safe at any volume.")

NETWORKS: dict[str, dict] = {
    "linkedin": {"kind": KIND, "type": "LINKEDIN", "label": "LinkedIn", "prefix": "",
                 "profile_url": "https://www.linkedin.com/in/{}", "limits": LIMITS_NOTE,
                 "uses": "linkedin.search, linkedin.profile, linkedin.invite, linkedin.message, linkedin.messages, linkedin.comment and linkedin.post",
                 "sends": ("Search people with linkedin.search, look them up with linkedin.profile, then linkedin.invite and "
                           "linkedin.message; read replies with linkedin.messages; comment on a post with linkedin.comment; "
                           "publish one with linkedin.post."),
                 "disconnect": "DELETE /v1/linkedin/accounts/<name>"},
    "instagram": {"kind": INSTAGRAM_KIND, "type": "INSTAGRAM", "label": "Instagram", "prefix": "ig-",
                  "profile_url": "https://www.instagram.com/{}/", "limits": IG_LIMITS_NOTE,
                  "uses": "instagram.profile, instagram.message and instagram.messages",
                  "sends": ("Look people up with instagram.profile (it returns the bio, the links, a business email when the "
                            "account exposes one, and the id a new chat needs), then instagram.message; read replies with "
                            "instagram.messages."),
                  "disconnect": "DELETE /v1/instagram/accounts/<name>"},
    "whatsapp": {"kind": WHATSAPP_KIND, "type": "WHATSAPP", "label": "WhatsApp", "prefix": "wa-",
                 "profile_url": "", "limits": "WhatsApp account restrictions apply; stop on provider_rate_limited.",
                 "uses": "whatsapp.profile, whatsapp.message and whatsapp.messages",
                 "sends": "Send with whatsapp.message using an international phone number, or read conversations with whatsapp.messages.",
                 "disconnect": "DELETE /v1/whatsapp/accounts/<name>"},
    "gmail": {"kind": GMAIL_KIND, "type": "GOOGLE_OAUTH", "auth_provider": "GOOGLE", "label": "Gmail", "prefix": "gm-",
              "profile_url": "", "limits": "Gmail and Google Workspace sending limits apply.",
              "uses": "gmail.send and gmail.messages",
              "sends": "Send or reply with gmail.send and read email with gmail.messages.",
              "disconnect": "DELETE /v1/gmail/accounts/<name>"},
}


def network(capability: str) -> dict:
    """The network a capability belongs to, from its prefix."""
    return NETWORKS[capability.split(".", 1)[0]]


def network_for_kind(kind: str) -> dict:
    return next(n for n in NETWORKS.values() if n["kind"] == kind)


CHAT_FILL_WORKERS = 8
CHAT_FILL_DEADLINE_S = 12.0


def send(method: str, url: str, **kw) -> httpx.Response:
    """All HTTP goes through here so tests can replace it."""
    return httpx.request(method, url, timeout=TIMEOUT_S, **kw)


def org_prefix(organization_id: str) -> str:
    """A short, stable, collision-free stand-in for the organization id: the
    hosted name is the only thing telling two workspaces' accounts apart
    inside one Unipile subscription, so truncating the id will not do."""
    return "rg-" + hashlib.sha256(str(organization_id).encode()).hexdigest()[:10]


def account_label(name) -> str:
    return _SLUG.sub("-", str(name or "main").lower()).strip("-")[:24] or "main"


def hosted_name(organization_id: str, label: str, prefix: str = "") -> str:
    """The name Unipile stores on the connected account: how a workspace's
    accounts are told apart inside the shared subscription. Deterministic, so
    re-minting a link for the same label adopts the same account. Instagram
    accounts carry the "ig-" prefix so "main" on both networks never collides."""
    return f"{org_prefix(organization_id)}-{prefix}{label}"


def notify_signature(hosted: str) -> str:
    """Signs the hosted name into the notify_url, so only links this server
    minted can drive the webhook. The account id in the callback is never
    trusted on its own."""
    return hmac.new(get_settings().api_key_hash_secret.encode(), hosted.encode(), hashlib.sha256).hexdigest()[:32]


def notify_url(hosted: str) -> str:
    return f"{get_settings().public_api_url.rstrip('/')}/v1/webhooks/unipile/{notify_signature(hosted)}"


def public_identifier(value) -> str:
    """'satyanadella' from a profile URL or a bare identifier; '' when neither."""
    s = str(value or "").strip()
    m = _PROFILE_URL.search(s)
    if m:
        return m.group(1).strip()
    if "/" in s or " " in s:
        return ""
    return s


def post_ref(value) -> str:
    """The id GET /posts takes for a LinkedIn post, from its URL, its urn or
    its id: the bare number for an activity, urn:li:ugcPost:<n> or
    urn:li:share:<n> otherwise; '' when the value names no post."""
    s = unquote(str(value or "").strip())
    if s.isdigit() and 10 <= len(s) <= 25:
        return s
    m = _POST.search(s)
    if not m:
        return ""
    kind = m.group(1).lower()
    return m.group(2) if kind == "activity" else f"urn:li:{'ugcPost' if kind == 'ugcpost' else 'share'}:{m.group(2)}"


def company_ref(value) -> str:
    """The company page a post is published as, from its numeric organization
    id, its page URL or its slug: digits or the slug; '' when the value names
    no page."""
    s = unquote(str(value or "").strip())
    if s.isdigit():
        return s if len(s) <= 20 else ""
    m = _COMPANY_URL.search(s)
    slug = (m.group(1) if m else s).strip().strip("/")
    return slug.lower() if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", slug) else ""


def instagram_handle(value) -> str:
    """'atelier.nord' from @atelier.nord, atelier.nord or instagram.com/atelier.nord/; '' when neither."""
    s = str(value or "").strip()
    m = _IG_URL.search(s)
    if m:
        s = m.group(1)
    s = s.lstrip("@").strip().rstrip("/")
    if not s or "/" in s or " " in s or s.lower() in ("p", "reel", "reels", "explore", "stories"):
        return ""
    return s


def plain(value) -> str:
    """A chat message as the recipient reads it. Agents sometimes write HTML
    entities ("C&amp;K"); LinkedIn, Instagram and WhatsApp show them as typed."""
    return entities.decode(str(value or "")).strip()


def degree(value) -> int | None:
    return _DEGREE.get(str(value or "").upper())


def sent_at(item: dict, now: datetime) -> datetime | None:
    """When an invitation went out: parsed_datetime when Unipile parsed it,
    else LinkedIn's relative label ("Sent 3 days ago", "Sent today"); None
    when neither reads."""
    try:
        when = datetime.fromisoformat(str(item.get("parsed_datetime") or "").replace("Z", "+00:00"))
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    label = str(item.get("date") or "").lower()
    if "just now" in label or "today" in label:
        return now
    if "yesterday" in label:
        return now - timedelta(days=1)
    m = _AGO.search(label)
    if not m:
        return None
    n = 1 if m.group(1).lower() in ("a", "an", "one") else int(m.group(1))
    return now - n * _AGO_UNITS[m.group(2).lower()]


def _link_expired(meta: dict) -> bool:
    try:
        expires = datetime.fromisoformat(str(meta.get("link_expires_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    return expires <= datetime.now(timezone.utc)


def account_row(row: dict, net: dict | None = None) -> dict:
    """One registry row as the customer sees it: the label agents pass as
    account_id, the Unipile id, the connection status and the profile behind
    it. Shared by linkedin.accounts, linkedin.account, GET /v1/linkedin/accounts
    and their Instagram twins."""
    net = net or NETWORKS["linkedin"]
    meta = dict(row.get("meta") or {})
    pending = str(row["external_id"]).startswith(PENDING)
    status = ("EXPIRED" if _link_expired(meta) else "PENDING") if pending else (meta.get("status") or "OK")
    public = meta.get("public_identifier") or ""
    return {"name": row["name"], "account_id": "" if pending else str(row["external_id"]), "status": status,
            "connected": status == "OK", "public_identifier": public,
            "profile_url": net["profile_url"].format(public) if public else "",
            "username": meta.get("username") or "", "connected_at": meta.get("connected_at") or "",
            "charged_through": meta.get("charged_through") or "", "renews_every_days": RENEWAL_DAYS,
            "unpaid_since": meta.get("unpaid_since") or "",
            "trial_until": meta.get("trial_until") or "",
            "link_expires_at": meta.get("link_expires_at") or "" if pending else ""}


def _withheld(resources, kind: str) -> int:
    """How many accounts of this kind the workspace has that the caller may not
    use (a team member's allocations, executor.ResourceStore); 0 from a plain registry."""
    count = getattr(resources, "withheld", None)
    return count(kind) if count else 0


def registry_listing(resources, net: dict | None = None) -> dict:
    """Every account the workspace holds on one network, connected first, as
    recorded in its registry: how many there are, which profile each one is,
    and which label to pass as account_id. Free and offline."""
    net = net or NETWORKS["linkedin"]
    label, key = net["label"], net["kind"].split("_", 1)[0]
    rows = sorted((account_row(r, net) for r in (resources.list(net["kind"]) if resources else [])),
                  key=lambda r: (not r["connected"], r["connected_at"] or "9", r["name"]))
    connected = [r for r in rows if r["connected"]]
    withheld = _withheld(resources, net["kind"])
    if not rows and withheld:
        step = (f"No {label} account in this workspace is allocated to you ({withheld} belong to teammates): ask an admin to "
                f"allocate one, or run {key}.account (pick a name) to connect your own.")
    elif not rows:
        step = f"No {label} account in this workspace: run {key}.account (pick a name) and open connect_url."
    elif not connected:
        waiting = [r for r in rows if r["status"] == "PENDING"]
        step = (f"A connect link was issued for \"{waiting[0]['name']}\" but nobody has signed in yet: open it, then run {key}.accounts again."
                if waiting else f"Every link has expired or every session dropped: run {key}.account with the name to get a fresh link.")
    elif len(connected) == 1:
        r = connected[0]
        step = (f"One connected account, \"{r['name']}\" ({r['profile_url'] or r['username'] or r['account_id']}): "
                f"{net['uses']} use it when account_id is omitted.")
    else:
        step = (f"{len(connected)} connected accounts ({', '.join(r['name'] for r in connected)}): pass account_id=<name> "
                f"on every {label} call to choose which one sends.")
    return {"accounts": rows, "count": len(connected), "total": len(rows), "next_step": step}


def _attendee_map(body: dict) -> dict:
    """provider_id -> who that is, from a ChatAttendeeList."""
    out = {}
    for a in (body.get("items") or []) if isinstance(body, dict) else []:
        if not isinstance(a, dict) or not a.get("provider_id"):
            continue
        spec = a.get("specifics") if isinstance(a.get("specifics"), dict) else {}
        out[str(a["provider_id"])] = {"name": a.get("name") or "", "profile_url": a.get("profile_url") or "",
                                      "picture_url": a.get("picture_url") or "",
                                      "headline": spec.get("occupation") or "", "is_self": bool(a.get("is_self")),
                                      "degree": degree(spec.get("network_distance"))}
    return out


def _detail(body: dict) -> str:
    text = str(body.get("detail") or body.get("title") or body.get("message") or body.get("error") or body.get("type") or "")
    if len(text) <= 500:
        return text
    return text[:200] + " ... " + text[-300:]


def _code(body: dict) -> str:
    """Unipile's machine-readable error type, e.g. errors/already_invited_recently → already_invited_recently."""
    return str(body.get("type") or body.get("code") or "").rsplit("/", 1)[-1].lower()


def reconnect_note(net: dict, name: str | None) -> str:
    """What a caller is told when a call finds the account's login dead: the
    exact call that returns its reconnect link. A bare {key}.account would
    answer about another account when the workspace has one that works."""
    key = net["kind"].split("_", 1)[0]
    who, call = (f'"{name}" ', f'{key}.account with name "{name}"') if name else ("", f"{key}.account")
    return (f"The {net['label']} account {who}is disconnected: run {call} to get a reconnect link (connect_url) and have "
            f"the account holder sign in again. {RECONNECT_BILLING} Do not connect it under a new name.")


def _commented(body: dict) -> bool:
    return bool(body.get("comment_id")) or body.get("object") == "CommentSent"


def _posted(body: dict) -> bool:
    """A post LinkedIn took: published (post_id) or accepted and still being
    processed (a draft_id, HTTP 202). Either way it must never be sent again."""
    return bool(body.get("post_id") or body.get("draft_id")) or body.get("object") == "PostCreated"


def _post_summary(post: dict) -> dict:
    """The post a comment went under, as the agent needs it next: who wrote it
    (the person to invite) and how much attention it has."""
    author = post.get("author") if isinstance(post.get("author"), dict) else {}
    public = str(author.get("public_identifier") or "")
    company = bool(author.get("is_company"))
    return {"post_url": str(post.get("share_url") or "").split("?", 1)[0], "post_text": str(post.get("text") or "")[:500],
            "posted_at": post.get("parsed_datetime") or post.get("date") or "",
            "reactions": post.get("reaction_counter"), "comments": post.get("comment_counter"),
            "author": {"name": author.get("name") or "", "headline": author.get("headline") or "",
                       "provider_id": author.get("id") or "", "public_identifier": public, "is_company": company,
                       "profile_url": (f"https://www.linkedin.com/{'company' if company else 'in'}/{public}" if public else "")}}


class UnipileAdapter:
    provider_slug = "unipile"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _org(self) -> str:
        org = (self.context or {}).get("organization_id")
        if not org:
            raise err("invalid_request", "Connected-account capabilities need an organization context.")
        return str(org)

    def _resources(self):
        return (self.context or {}).get("resources")

    def _resolve_account(self, value, net: dict, hint: str = "") -> str:
        """The Unipile account id for an owned account on this network, from
        its id, its label, or the only account the workspace has. hint is
        appended to the not-connected errors (a way around connecting)."""
        res = self._resources()
        kind, label, key = net["kind"], net["label"], net["kind"].split("_", 1)[0]
        if res is None:
            raise err("invalid_request", f"{key} capabilities need the organization's resource registry.")
        if value is not None and not isinstance(value, str):
            raise err("invalid_request", "account_id must be a single string ID or account label, not an array or object.")
        wanted = str(value or "").strip()
        if wanted:
            row = res.find_by_external_id(kind, wanted) or res.get(kind, account_label(wanted))
            if not row:
                raise err("forbidden", f"account_id does not belong to this organization; connect one with {key}.account.")
            if str(row["external_id"]).startswith(PENDING):
                raise err("invalid_request",
                          f"The {label} account \"{row['name']}\" has not finished connecting: run {key}.account and open connect_url.{hint}")
            return str(row["external_id"])
        all_rows = res.list(kind)
        rows = [r for r in all_rows if not str(r["external_id"]).startswith(PENDING)]
        if not rows:
            if all_rows:
                raise err("invalid_request",
                          f"{'An' if label[0] in 'AEIOU' else 'A'} {label} connect link was issued but nobody has finished connecting yet: "
                          f"open connect_url from {key}.account, then try again.{hint}")
            if _withheld(res, kind):
                raise err("forbidden", f"No {label} account in this workspace is allocated to you. Ask an admin to "
                                       f"allocate one (dashboard, Settings, Team), or connect your own with {key}.account.{hint}")
            raise err("invalid_request", f"No {label} account connected yet: run {key}.account first and open connect_url.{hint}")
        if len(rows) > 1:
            names = ", ".join(sorted(r["name"] for r in rows))
            raise err("invalid_request", f"account_id is required: this workspace has {len(rows)} {label} accounts ({names}).")
        return str(rows[0]["external_id"])

    def _note_cap(self, account_id: str) -> int:
        """LinkedIn allows a 300-character invitation note on a Premium account and
        200 without one; the registry keeps premiumFeatures from the sign-in."""
        res = self._resources()
        row = res.find_by_external_id("linkedin_account", account_id) if res is not None else None
        return MAX_NOTE if (row or {}).get("meta", {}).get("premium") else MAX_NOTE_FREE

    def _invite_cap(self, account_id: str) -> int:
        """The invitations a day the send pacing gate lets this account send: the
        report must never promise more than the gate will let through."""
        res = self._resources()
        row = res.find_by_external_id("linkedin_account", account_id) if res is not None else None
        return pacing.daily_cap(pacing.RULES["linkedin.invite"], (row or {}).get("created_at"), datetime.now(timezone.utc),
                                pacing.override((row or {}).get("meta"), "linkedin.invite"))

    @staticmethod
    def _identifier(payload: dict) -> str:
        """The person to address, from profile_url or provider_id; '' when neither."""
        pid = payload.get("provider_id")
        if pid is not None and not isinstance(pid, str):
            raise err("invalid_request", "provider_id must be a single string id.")
        return public_identifier(payload.get("profile_url")) or str(pid or "").strip()

    @staticmethod
    def _ig_identifier(payload: dict) -> str:
        """The Instagram account to address: handle, profile_url or provider_id; '' when none."""
        pid = payload.get("provider_id")
        if pid is not None and not isinstance(pid, str):
            raise err("invalid_request", "provider_id must be a single string id.")
        return instagram_handle(payload.get("handle")) or instagram_handle(payload.get("profile_url")) or str(pid or "").strip()

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"unipile does not serve {capability}.")
        self._org()
        net, action = network(capability), capability.split(".", 1)[1]
        if action == "accounts":
            return {"inmail_credits": True} if capability == "linkedin.accounts" and payload.get("inmail_credits") else {}
        if action == "account":
            return {**payload, "name": account_label(payload.get("name")), "_named": bool(str(payload.get("name") or "").strip())}
        hint = PROFILE_WITHOUT_ACCOUNT if capability == "linkedin.profile" else ""
        payload = {**payload, "account_id": self._resolve_account(payload.get("account_id"), net, hint)}
        if capability in ("whatsapp.profile", "whatsapp.message"):
            chat_id = path_id(payload.get("chat_id"), "chat_id") if payload.get("chat_id") else ""
            ident = "" if chat_id and capability == "whatsapp.message" else self._whatsapp_identifier(payload)
            if capability == "whatsapp.profile":
                return {**payload, "identifier": ident}
            text = payload.get("text")
            if not isinstance(text, str) or not plain(text):
                raise err("invalid_request", "text must be a non-empty string.")
            return {**payload, "identifier": ident, "chat_id": chat_id, "text": plain(text)}
        if capability == "gmail.send":
            recipients = {}
            for field in ("to", "cc", "bcc"):
                values = payload.get(field, [])
                if not isinstance(values, list) or (field == "to" and not values):
                    raise err("invalid_request", f"{field} must be an array of email addresses; to must not be empty.")
                if any(not isinstance(v, str) or not _EMAIL.fullmatch(v.strip()) for v in values):
                    raise err("invalid_request", f"{field} must contain valid email addresses.")
                recipients[field] = [v.strip() for v in values]
            if sum(map(len, recipients.values())) > 50:
                raise err("invalid_request", "At most 50 recipients across to, cc and bcc are allowed.")
            for field in ("subject", "text", "html"):
                if field in payload and not isinstance(payload[field], str):
                    raise err("invalid_request", f"{field} must be a string.")
            if not (payload.get("text", "").strip() or payload.get("html", "").strip()):
                raise err("invalid_request", "text or html is required.")
            reply = path_id(payload.get("in_reply_to"), "in_reply_to") if payload.get("in_reply_to") else ""
            return {**payload, **recipients, "in_reply_to": reply}
        if capability == "linkedin.invitations_sent":
            return {"account_id": payload["account_id"]}
        if capability == "instagram.profile":
            ident = self._ig_identifier(payload)
            if not ident:
                raise err("invalid_request", "handle (@name), profile_url (https://www.instagram.com/<name>/) or provider_id is required.")
            return {**payload, "identifier": path_id(ident, "handle")}
        if capability == "instagram.message":
            text = plain(payload.get("text"))
            if not text:
                raise err("invalid_request", "text is required.")
            chat_id = path_id(payload.get("chat_id"), "chat_id") if payload.get("chat_id") else ""
            messaging_id = str(payload.get("messaging_id") or "").strip()
            if messaging_id and not isinstance(payload.get("messaging_id"), str):
                raise err("invalid_request", "messaging_id must be a single string id.")
            ident = self._ig_identifier(payload)
            if not chat_id and not ident and not messaging_id:
                raise err("invalid_request", "chat_id (reply in a thread), or handle / profile_url / messaging_id (new conversation) is required.")
            return {**payload, "text": text, "chat_id": chat_id, "identifier": path_id(ident, "handle") if ident else "",
                    "messaging_id": messaging_id}
        if capability == "linkedin.profile":
            ident = self._identifier(payload)
            if not ident:
                raise err("invalid_request", "profile_url (https://www.linkedin.com/in/<name>) or provider_id is required.")
            return {**payload, "identifier": path_id(ident, "provider_id")}
        if capability == "linkedin.search":
            if not (str(payload.get("keywords") or "").strip() or str(payload.get("url") or "").strip()):
                raise err("invalid_request", "keywords (or a LinkedIn search url) is required.")
            api = str(payload.get("api") or "classic").lower()
            if api not in ("classic", "sales_navigator"):
                raise err("invalid_request", "api must be classic or sales_navigator.")
            limit = max(1, min(int(payload.get("limit") or 10), 100))
            return {**payload, "api": api, "limit": limit}
        if capability == "linkedin.invite":
            ident = self._identifier(payload)
            if not ident:
                raise err("invalid_request", "profile_url (https://www.linkedin.com/in/<name>) or provider_id is required.")
            note = plain(payload.get("message"))
            cap = self._note_cap(payload["account_id"])
            if len(note) > cap:
                raise err("invalid_request",
                          f"message is {len(note)} characters; LinkedIn caps an invitation note at {cap} on this account"
                          + (f" ({MAX_NOTE} with Premium)." if cap < MAX_NOTE else "."))
            email = str(payload.get("email") or "").strip()
            if email and not _EMAIL.match(email):
                raise err("invalid_request", "email must be a valid address when given.")
            return {**payload, "identifier": path_id(ident, "provider_id"), "message": note, "email": email}
        if capability == "linkedin.message":
            text = plain(payload.get("text"))
            if not text:
                raise err("invalid_request", "text is required.")
            chat_id = path_id(payload.get("chat_id"), "chat_id") if payload.get("chat_id") else ""
            ident = self._identifier(payload)
            if not chat_id and not ident:
                raise err("invalid_request", "chat_id (reply in a thread) or profile_url / provider_id (new conversation) is required.")
            if ident:
                ident = path_id(ident, "provider_id")
            subject = plain(payload.get("subject"))
            if payload.get("inmail") and not subject:
                raise err("invalid_request", "subject is required for an InMail.")
            api = str(payload.get("api") or "classic").lower()
            if api not in MESSAGE_APIS:
                raise err("invalid_request", "api must be classic, recruiter or sales_navigator.")
            if api != "classic" and not chat_id and not subject:
                raise err("invalid_request", f"subject is required with api {api}: a new conversation there is an InMail.")
            files = attachments.validate(payload.get("attachments"))
            return {**payload, "text": text, "subject": subject, "chat_id": chat_id, "identifier": ident, "api": api,
                    "attachments": files}
        if capability == "linkedin.comment":
            ref = post_ref(payload.get("post_url")) or post_ref(payload.get("post_id"))
            if not ref:
                raise err("invalid_request", "post_url (the LinkedIn post's link) or post_id (its activity id or urn) is required.")
            text = plain(payload.get("text"))
            if not text:
                raise err("invalid_request", "text is required.")
            if len(text) > MAX_COMMENT:
                raise err("invalid_request", f"text is {len(text)} characters; a LinkedIn comment holds at most {MAX_COMMENT}.")
            comment_id = path_id(payload.get("comment_id"), "comment_id") if payload.get("comment_id") else ""
            return {**payload, "post_ref": ref, "text": text, "comment_id": comment_id}
        if capability == "linkedin.post":
            if not isinstance(payload.get("text"), str) or not plain(payload["text"]):
                raise err("invalid_request", "text is required: the post as it should read on LinkedIn.")
            text = plain(payload["text"])
            if len(text) > MAX_POST:
                raise err("invalid_request", f"text is {len(text)} characters; a LinkedIn post holds at most {MAX_POST}.")
            link = str(payload.get("link") or "").strip()
            if link and (not _LINK.fullmatch(link) or len(link) > 2000):
                raise err("invalid_request", "link must be one http(s) URL: it shows under the post as a preview card.")
            company = company_ref(payload.get("as_company"))
            if payload.get("as_company") not in (None, "") and not company:
                raise err("invalid_request", "as_company must be the company page's URL (linkedin.com/company/<name>), "
                                             "its name in that URL, or its numeric organization id.")
            files = attachments.validate(payload.get("attachments"))
            if link and files:
                raise err("invalid_request", "A post carries a link preview or attachments, not both: LinkedIn shows one.")
            return {**payload, "text": text, "link": link, "as_company": company, "attachments": files}
        limit = max(1, min(int(payload.get("limit") or DEFAULT_LIMIT), 100))
        after = payload.get("after")
        if after is not None and after != "":
            try:
                if not isinstance(after, str):
                    raise ValueError
                parsed = datetime.fromisoformat(after.strip())
                if parsed.tzinfo is None:
                    raise ValueError
                after = parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            except (ValueError, OverflowError):
                raise err("invalid_request", "after must be an ISO 8601 timestamp with a timezone, e.g. 2026-09-04T13:17:00Z.")
            payload = {**payload, "after": after}
        chat_id = path_id(payload.get("chat_id"), "chat_id") if payload.get("chat_id") else ""
        if capability == "gmail.messages":
            message_id = path_id(payload.get("message_id"), "message_id") if payload.get("message_id") else ""
            for field in ("cursor", "search", "from", "to", "folder", "thread_id"):
                if field in payload and not isinstance(payload[field], str):
                    raise err("invalid_request", f"{field} must be a string.")
            return {**payload, "limit": limit, "message_id": message_id}
        return {**payload, "limit": limit, "chat_id": chat_id}

    @staticmethod
    def _whatsapp_identifier(payload: dict) -> str:
        provider_id = payload.get("provider_id")
        if provider_id is not None:
            if not isinstance(provider_id, str) or not re.fullmatch(r"[0-9]+@(?:s\.whatsapp\.net|lid)", provider_id):
                raise err("invalid_request", "provider_id must be a WhatsApp user ID ending in @s.whatsapp.net or @lid.")
            return provider_id
        phone = payload.get("phone")
        if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9 ()-]{5,25}", phone):
            raise err("invalid_request", "phone must be an international number beginning with + and a country code.")
        digits = re.sub(r"[^0-9]", "", phone)
        if not 7 <= len(digits) <= 15:
            raise err("invalid_request", "phone must contain 7 to 15 digits including the country code.")
        return digits + "@s.whatsapp.net"

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def _base(self) -> str:
        return get_settings().unipile_dsn.rstrip("/") + "/api/v1"

    def _headers(self) -> dict:
        return {"X-API-KEY": get_settings().unipile_api_key, "Accept": "application/json"}

    def _call(self, method: str, path: str, **kw) -> tuple[int, dict]:
        r = send(method, self._base() + path, headers=self._headers(), **kw)
        return r.status_code, parse_json(r)

    def _lookup_provider_id(self, account_id: str, identifier: str) -> tuple[int, dict, str]:
        """A LinkedIn internal id (ACoAAA...) from a public identifier; internal ids pass through."""
        if identifier.startswith("ACo") or identifier.startswith("ACw"):
            return 200, {}, identifier
        code, body = self._call("GET", f"/users/{identifier}", params={"account_id": account_id})
        return code, body, str(body.get("provider_id") or "") if code < 400 else ""

    def _product_id(self, account_id: str, identifier: str, api: str) -> tuple[int, dict, str]:
        """The id a new conversation is addressed to in one LinkedIn product.
        Recruiter and Sales Navigator know a member by their own id (AE...,
        ACw...), which the profile route returns when asked through that
        product; an id already in the product's form passes through."""
        if api != "classic" and identifier.startswith(MESSAGE_APIS[api][1]):
            return 200, {}, identifier
        code, body, provider_id = self._lookup_provider_id(account_id, identifier)
        if api == "classic" or not provider_id:
            return code, body, provider_id
        code, body = self._call("GET", f"/users/{provider_id}", params={"account_id": account_id, "linkedin_api": api})
        return code, body, str(body.get("provider_id") or "") if code < 400 else ""

    def _lookup_messaging_id(self, account_id: str, identifier: str) -> tuple[int, dict, str]:
        """The id Instagram chats are addressed to (provider_messaging_id), from
        a handle or provider id. Unipile documents attendees_ids as the
        messaging id on Instagram, so the plain provider_id is only a fallback."""
        code, body = self._call("GET", f"/users/{identifier}", params={"account_id": account_id})
        if code >= 400:
            return code, body, ""
        return code, body, str(body.get("provider_messaging_id") or body.get("provider_id") or "")

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        response = self._execute(capability, payload)
        if response.status_code in (401, 403) and isinstance(response.payload, dict):
            res, account_id = self._resources(), payload.get("account_id")
            row = res.find_by_external_id(network(capability)["kind"], str(account_id)) if res and account_id else None
            if row:
                response.payload = {**response.payload, "_account": row["name"],
                                    "_account_status": (row.get("meta") or {}).get("status")}
        return response

    def _execute(self, capability: str, payload: dict) -> RawProviderResponse:
        started = time.monotonic()
        net, action = network(capability), capability.split(".", 1)[1]
        try:
            if action == "accounts":
                code, body = self._execute_accounts(net, payload)
                if code < 400:
                    body = {**body, "_plan_note": self._plan_note(net, body.get("accounts") or [])}
            elif action == "account":
                code, body = self._execute_account(payload, net)
                if code < 400:
                    listing = registry_listing(self._resources(), net)
                    body = {**body, "_accounts": listing, "_plan_note": self._plan_note(net, listing["accounts"])}
            elif capability == "instagram.profile":
                code, body = self._call("GET", f"/users/{payload['identifier']}", params={"account_id": payload["account_id"]})
            elif capability == "instagram.message":
                code, body = self._execute_instagram_message(payload)
            elif capability == "whatsapp.profile":
                code, body = self._call("GET", f"/users/{payload['identifier']}", params={"account_id": payload["account_id"]})
            elif capability == "whatsapp.message":
                code, body = self._execute_whatsapp_message(payload)
            elif capability == "gmail.send":
                code, body = self._execute_gmail_send(payload)
            elif capability == "gmail.messages":
                code, body = self._execute_gmail_messages(payload)
            elif capability == "linkedin.profile":
                params = {"account_id": payload["account_id"], "notify": "true" if payload.get("notify") else "false"}
                if payload.get("full"):
                    params["linkedin_sections"] = "*"
                code, body = self._call("GET", f"/users/{payload['identifier']}", params=params)
            elif capability == "linkedin.search":
                code, body = self._execute_search(payload)
            elif capability == "linkedin.invite":
                code, body, provider_id = self._lookup_provider_id(payload["account_id"], payload["identifier"])
                if not provider_id:
                    body = body or {"detail": "profile not found"}
                    return RawProviderResponse(code if code >= 400 else 404, {**body, "_stage": "lookup"},
                                               int((time.monotonic() - started) * 1000))
                req = {"account_id": payload["account_id"], "provider_id": provider_id}
                if payload.get("message"):
                    req["message"] = payload["message"]
                if payload.get("email"):
                    req["user_email"] = payload["email"]
                code, body = self._call("POST", "/users/invite", json=req)
                body = {**body, "_provider_id": provider_id, "_noted": bool(payload.get("message")),
                        "_premium": self._note_cap(payload["account_id"]) == MAX_NOTE}
            elif capability == "linkedin.invitations_sent":
                code, body = self._execute_invitations_sent(payload)
                body = {**body, "_premium": self._note_cap(payload["account_id"]) == MAX_NOTE,
                        "_daily_cap": self._invite_cap(payload["account_id"])}
            elif capability == "linkedin.message":
                code, body = self._execute_message(payload)
            elif capability == "linkedin.comment":
                code, body = self._execute_comment(payload)
            elif capability == "linkedin.post":
                code, body = self._execute_post(payload)
            else:
                code, body = self._execute_messages(payload, net)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "unipile timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def _execute_invitations_sent(self, payload: dict) -> tuple[int, dict]:
        """Every pending invitation on the account, up to SENT_PAGES pages. A
        failure after the first page keeps what was read and marks the list
        incomplete, so the counts stay a floor rather than an error."""
        items: list = []
        cursor, complete = "", False
        for page in range(SENT_PAGES):
            params: dict = {"account_id": payload["account_id"], "limit": SENT_PAGE}
            if cursor:
                params["cursor"] = cursor
            code, body = self._call("GET", "/users/invite/sent", params=params)
            if code >= 400:
                if page == 0:
                    return code, body
                break
            items += [i for i in (body.get("items") or []) if isinstance(i, dict)]
            cursor = str(body.get("cursor") or "")
            if not cursor:
                complete = True
                break
        return 200, {"items": items, "_complete": complete, "_account_id": payload["account_id"]}

    def _execute_account(self, payload: dict, net: dict) -> tuple[int, dict]:
        """Connected: report status (and a reconnect link when the session
        died). Not yet: adopt an account that finished the hosted sign-in
        since the last call, else mint a connect link."""
        org, label, kind = self._org(), payload["name"], net["kind"]
        res = self._resources()
        if res and not payload.get("_named"):
            linked = [r for r in res.list(kind) if not str(r["external_id"]).startswith(PENDING)]
            connected = ([r for r in linked if (r.get("meta") or {}).get("status") in (None, "OK")]
                         or [r for r in linked if (r.get("meta") or {}).get("status") != DISCONNECTED])
            if connected:
                label = sorted(connected, key=lambda r: ((r.get("meta") or {}).get("connected_at") or "9", r["name"]))[0]["name"]
        name = hosted_name(org, label, net["prefix"])
        owned = res.get(kind, label) if res else None
        account: dict | None = None
        if owned and str(owned["external_id"]).startswith(PENDING):
            account = self._candidate(owned, net)
            owned = None
        if owned and account is None:
            code, body = self._call("GET", f"/accounts/{owned['external_id']}")
            if code < 400 and body.get("id"):
                account = body
            elif code != 404:
                return code, body
        if account is None:
            code, body = self._call("GET", "/accounts", params={"limit": 250})
            if code >= 400:
                return code, body
            for item in body.get("items") or []:
                if isinstance(item, dict) and item.get("name") == name and str(item.get("type") or "").upper() == net["type"]:
                    account = item
                    break
        if account is None:
            return self._connect_link(name, payload, None, net)
        status = self._status(account)
        created = not owned or owned["external_id"] != str(account["id"])
        twin = self._duplicate_of(kind, label, account) if created and res else None
        if twin:
            code, body = self._call("GET", f"/accounts/{twin['external_id']}")
            if code >= 400 or not body.get("id"):
                return code if code >= 400 else 502, body
            label, account, owned = twin["name"], body, res.get(kind, twin["name"])
            status, created = self._status(account), False
        if res:
            res.put(kind, label, str(account["id"]), self._meta(account, status, (owned or {}).get("meta")))
            if created:
                self._charge_first_seat(kind, label)
        out = {**account, "_status": status, "_created": created, "_label": label}
        if status == DROPPED:
            link_code, link = self._connect_link(name, payload, str(account["id"]), net)
            out["_reconnect"] = link if link_code < 400 else {}
        return 200, out

    def _execute_accounts(self, net: dict, payload: dict | None = None) -> tuple[int, dict]:
        """The registry listing, with every connected account's status
        refreshed from Unipile first (a session that dropped since the last
        call shows as CREDENTIALS, a seat released upstream as DISCONNECTED).
        An upstream hiccup falls back to the recorded status. On request,
        each connected LinkedIn account also carries its InMail credits."""
        res = self._resources()
        for row in (res.list(net["kind"]) if res else []):
            ext = str(row["external_id"])
            if ext.startswith(PENDING):
                account = self._candidate(row, net)
                if account and not self._duplicate_of(net["kind"], row["name"], account):
                    res.put(net["kind"], row["name"], str(account["id"]), self._meta(account, self._status(account), row.get("meta")))
                    self._charge_first_seat(net["kind"], row["name"])
                continue
            previous = dict(row.get("meta") or {})
            try:
                code, account = self._call("GET", f"/accounts/{ext}")
            except httpx.HTTPError:
                continue
            if code == 404:
                res.put(net["kind"], row["name"], ext, {**previous, "status": DISCONNECTED})
            elif code < 400 and account.get("id"):
                res.put(net["kind"], row["name"], ext, self._meta(account, self._status(account), previous))
        listing = registry_listing(res, net)
        if (payload or {}).get("inmail_credits"):
            for row in listing["accounts"]:
                if row["connected"]:
                    row["inmail_credits"] = self._inmail_credits(row["account_id"])
        return 200, listing

    def _plan_note(self, net: dict, rows: list[dict]) -> str:
        """What to tell the user about plans and the trial connection next to
        this listing (app/ops/linkedin.py trial_note). Empty without a registry."""
        db = getattr(self._resources(), "db", None)
        if db is None:
            return ""
        from ..ops import linkedin as seats

        return seats.trial_note(db, self._org(), net, rows)

    def _inmail_credits(self, account_id: str) -> dict | None:
        """The InMail credits one account has left, keyed by the api value
        linkedin.message sends through; null for a product the account does
        not have, and None when LinkedIn would not say."""
        try:
            code, body = self._call("GET", "/linkedin/inmail_balance", params={"account_id": account_id})
        except httpx.HTTPError:
            return None
        if code >= 400:
            return None
        return {"classic": body.get("premium"), "recruiter": body.get("recruiter"), "sales_navigator": body.get("sales_navigator")}

    def _charge_first_seat(self, kind: str, label: str) -> None:
        """Charge a just-adopted account's first month now (app/ops/linkedin.py)
        on the registry's own session. A store without one, or a charge that
        fails, leaves it to the hourly sweep: the account stays connected."""
        db = getattr(self._resources(), "db", None)
        if db is None:
            return
        from ..ops import linkedin as seats

        try:
            seats.charge_on_connect(db, self._org(), kind, label)
        except Exception:
            db.rollback()

    def _duplicate_of(self, kind: str, label: str, account: dict) -> dict | None:
        """When a just-finished sign-in is a person this workspace already holds
        a working seat for (app/ops/linkedin.py live_twin), delete the new
        Unipile account, drop the pending row under label and return the seat
        they have ({name, external_id}). None when it is a new person."""
        db = getattr(self._resources(), "db", None)
        if db is None:
            return None
        from ..models import OrganizationResource
        from ..ops import linkedin as seats

        twin = seats.live_twin(db, self._org(), kind, self._meta(account, self._status(account)),
                               exclude_external=str(account.get("id") or ""))
        if twin is None or twin.name == label:
            return None
        try:
            self._call("DELETE", f"/accounts/{account['id']}")
        except httpx.HTTPError:
            pass
        stale = (db.query(OrganizationResource)
                 .filter_by(organization_id=self._org(), provider="unipile", kind=kind, name=label).first())
        if stale is not None and str(stale.external_id).startswith(PENDING):
            db.delete(stale)
            db.commit()
        return {"name": twin.name, "external_id": twin.external_id}

    def _candidate(self, row: dict, net: dict) -> dict | None:
        """The account behind a pending row whose sign-in callback arrived
        but could not be completed (the webhook stores its id as
        candidate_account_id), or None."""
        candidate = str((row.get("meta") or {}).get("candidate_account_id") or "")
        if not candidate:
            return None
        try:
            code, body = self._call("GET", f"/accounts/{candidate}")
        except httpx.HTTPError:
            return None
        if code < 400 and str(body.get("id") or "") == candidate and str(body.get("type") or "").upper() == net["type"]:
            return body
        return None

    def _connect_link(self, name: str, payload: dict, reconnect: str | None, net: dict) -> tuple[int, dict]:
        db = getattr(self._resources(), "db", None)
        if not reconnect and db is not None:
            from ..ops import linkedin as seats

            wanted = payload.get("name") or account_label(None)
            if not seats.may_connect(db, self._org(), net["kind"], wanted):
                raise seats.plan_refusal(db, self._org(), net["label"], net["kind"])
            on_trial = not seats.on_plan(db, self._org())
        else:
            on_trial = False
        expires = datetime.now(timezone.utc) + LINK_TTL
        req: dict = {"type": "reconnect" if reconnect else "create", "api_url": get_settings().unipile_dsn.rstrip("/"),
                     "expiresOn": expires.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "name": name,
                     "notify_url": notify_url(name)}
        if reconnect:
            req["reconnect_account"] = reconnect
        else:
            req["providers"] = [net.get("auth_provider", net["type"])]
        if payload.get("return_url"):
            req["success_redirect_url"] = str(payload["return_url"])
        code, body = self._call("POST", "/hosted/accounts/link", json=req)
        if code >= 400:
            return code, body
        res = self._resources()
        label = payload.get("name") or account_label(None)
        if res and not reconnect:
            meta = {"status": "PENDING", "hosted_name": name, "link_expires_at": expires.isoformat().replace("+00:00", "Z")}
            candidate = ((res.get(net["kind"], label) or {}).get("meta") or {}).get("candidate_account_id")
            if candidate:
                meta["candidate_account_id"] = candidate
            res.put(net["kind"], label, PENDING + name, meta)
        return code, {**body, "_expires_at": expires.isoformat().replace("+00:00", "Z"), "_label": label,
                      "_status": "RECONNECT" if reconnect else "PENDING", "_created": False, "_trial": on_trial}

    @staticmethod
    def _status(account: dict) -> str:
        sources = [s for s in (account.get("sources") or []) if isinstance(s, dict)]
        statuses = [str(s.get("status") or "") for s in sources]
        if not statuses:
            return "OK"
        for bad in ("CREDENTIALS", "ERROR", "STOPPED", "PERMISSIONS", "CONNECTING"):
            if bad in statuses:
                return bad
        return statuses[0] or "OK"

    @staticmethod
    def _meta(account: dict, status: str, previous: dict | None = None) -> dict:
        im = ((account.get("connection_params") or {}).get("im") or {}) if isinstance(account.get("connection_params"), dict) else {}
        public = im.get("publicIdentifier") or ""
        if not public and str(account.get("type") or "").upper() == "INSTAGRAM":
            public = im.get("username") or ""
        meta = {"status": status, "hosted_name": account.get("name") or (previous or {}).get("hosted_name") or "",
                "username": im.get("username") or "", "public_identifier": public,
                "premium": list(im.get("premiumFeatures") or []), "connected_at": account.get("created_at") or ""}
        if account.get("type") == "WHATSAPP":
            meta["username"] = im.get("phone_number") or ""
        elif account.get("type") == "GOOGLE_OAUTH":
            meta["username"] = ((account.get("connection_params") or {}).get("mail") or {}).get("username") or ""
        for key in ("charged_through", "last_charge_at", "unpaid_since", "trial_until", pacing.OVERRIDE_KEY):
            if (previous or {}).get(key):
                meta[key] = previous[key]
        return meta

    def _execute_search(self, payload: dict) -> tuple[int, dict]:
        account_id = payload["account_id"]
        body: dict = {"api": payload["api"], "category": "people"}
        if payload.get("url"):
            body["url"] = str(payload["url"])
        if payload.get("keywords"):
            body["keywords"] = str(payload["keywords"])
        distances = payload.get("network_distance")
        if distances:
            body["network_distance"] = [int(d) for d in (distances if isinstance(distances, list) else [distances]) if str(d).isdigit() and 1 <= int(d) <= 3]
        dropped: dict[str, list[str]] = {}
        for key, kind in FILTER_TYPES.items():
            value = payload.get(key)
            if not value:
                continue
            ids, unresolved = self._resolve_ids(account_id, kind, value)
            if unresolved:
                dropped[key] = unresolved
            if ids:
                body[key] = {"include": ids} if body["api"] == "sales_navigator" else ids
        params = {"account_id": account_id, "limit": payload["limit"]}
        if payload.get("cursor"):
            params["cursor"] = str(payload["cursor"])
        code, found = self._call("POST", "/linkedin/search", params=params, json=body)
        if dropped and code < 400:
            found = {**found, "_dropped": dropped}
        return code, found

    def _resolve_ids(self, account_id: str, kind: str, values) -> tuple[list[str], list[str]]:
        """LinkedIn parameter ids for one search filter, as the numeric strings
        Unipile's schema wants (pattern ^\\d+$). Numeric values pass through;
        names resolve to their first match on GET /linkedin/search/parameters.
        A name that matches nothing comes back in the second list so the
        caller can drop the filter and say so, instead of sending a body that
        fails the whole search."""
        ids: list[str] = []
        unresolved: list[str] = []
        for raw in (values if isinstance(values, list) else [values]):
            name = str(raw).strip()
            if not name:
                continue
            if name.isdigit():
                ids.append(name)
                continue
            code, found = self._call("GET", "/linkedin/search/parameters",
                                     params={"account_id": account_id, "type": kind, "keywords": name, "limit": 1})
            items = (found.get("items") or []) if code < 400 else []
            first = items[0] if items and isinstance(items[0], dict) else {}
            found_id = str(first.get("id") if first.get("id") is not None else "").strip()
            if found_id.isdigit():
                ids.append(found_id)
            else:
                unresolved.append(name)
        return ids, unresolved

    def _owned_chat(self, chat_id: str, net: dict | None = None) -> tuple[int, dict, str]:
        """Fetch a chat and refuse it unless it belongs to one of this
        workspace's connected accounts on this network. Chat ids are global
        to the shared Unipile subscription, so the id alone proves nothing."""
        net = net or NETWORKS["linkedin"]
        code, chat = self._call("GET", f"/chats/{chat_id}")
        if code >= 400:
            return code, chat, ""
        res = self._resources()
        owned = {str(r["external_id"]) for r in (res.list(net["kind"]) if res else [])
                 if not str(r["external_id"]).startswith(PENDING)}
        owner = str(chat.get("account_id") or "")
        if not owner or owner not in owned:
            raise err("forbidden", f"chat_id does not belong to a {net['label']} account connected to this organization.")
        return code, chat, owner

    def _execute_instagram_message(self, payload: dict) -> tuple[int, dict]:
        """Reply in a thread, or open a chat with the person's messaging id
        (looked up from the handle when the caller did not pass it)."""
        account_id, net = payload["account_id"], NETWORKS["instagram"]
        if payload["chat_id"]:
            code, chat, owner = self._owned_chat(payload["chat_id"], net)
            if code >= 400:
                return code, chat
            fields = [("account_id", (None, owner)), ("text", (None, payload["text"]))]
            code, body = self._call("POST", f"/chats/{payload['chat_id']}/messages", files=fields)
            return code, {**body, "chat_id": payload["chat_id"]}
        messaging_id, looked_up = payload.get("messaging_id") or "", {}
        if not messaging_id:
            code, looked_up, messaging_id = self._lookup_messaging_id(account_id, payload["identifier"])
            if not messaging_id:
                return (code if code >= 400 else 404), {**(looked_up or {"detail": "profile not found"}), "_stage": "lookup"}
        fields = [("account_id", (None, account_id)), ("attendees_ids", (None, messaging_id)), ("text", (None, payload["text"]))]
        code, body = self._call("POST", "/chats", files=fields)
        return code, {**body, "_messaging_id": messaging_id, "_provider_id": str(looked_up.get("provider_id") or ""),
                      "_handle": str(looked_up.get("public_identifier") or payload.get("identifier") or "")}

    def _execute_whatsapp_message(self, payload: dict) -> tuple[int, dict]:
        account_id = payload["account_id"]
        fields = [("account_id", (None, account_id)), ("text", (None, payload["text"]))]
        if payload["chat_id"]:
            code, chat, owner = self._owned_chat(payload["chat_id"], NETWORKS["whatsapp"])
            if code >= 400:
                return code, chat
            if owner != account_id:
                raise err("forbidden", "chat_id does not belong to the selected WhatsApp account.")
            code, body = self._call("POST", f"/chats/{payload['chat_id']}/messages", files=fields)
            return code, {**body, "chat_id": payload["chat_id"]}
        fields.append(("attendees_ids", (None, payload["identifier"])))
        code, body = self._call("POST", "/chats", files=fields)
        return code, {**body, "_provider_id": payload["identifier"]}

    def _owned_email(self, email_id: str, account_id: str) -> tuple[int, dict]:
        code, body = self._call("GET", f"/emails/{email_id}", params={"account_id": account_id})
        if code < 400 and str(body.get("account_id") or "") != account_id:
            raise err("forbidden", "message_id does not belong to the selected Gmail account.")
        return code, body

    def _execute_gmail_send(self, payload: dict) -> tuple[int, dict]:
        req = {"account_id": payload["account_id"], "subject": payload.get("subject") or "",
               "body": payload.get("html") or html.escape(payload.get("text") or "").replace("\n", "<br>"),
               **{k: [{"identifier": email} for email in payload[k]] for k in ("to", "cc", "bcc") if payload[k]}}
        if payload["in_reply_to"]:
            code, parent = self._owned_email(payload["in_reply_to"], payload["account_id"])
            if code >= 400:
                return code, parent
            req["reply_to"] = parent.get("id") or payload["in_reply_to"]
            if not payload.get("subject"):
                req["subject"] = parent.get("subject") or ""
        return self._call("POST", "/emails", json=req)

    def _execute_gmail_messages(self, payload: dict) -> tuple[int, dict]:
        if payload["message_id"]:
            code, body = self._owned_email(payload["message_id"], payload["account_id"])
            return code, {**body, "_single_email": True}
        params = {"account_id": payload["account_id"], "limit": payload["limit"], "meta_only": "false"}
        for key in ("cursor", "after", "search", "from", "to", "folder", "thread_id"):
            if payload.get(key):
                params[key] = payload[key]
        code, body = self._call("GET", "/emails", params=params)
        if code < 400:
            for item in body.get("items") or []:
                if not isinstance(item, dict) or str(item.get("account_id") or "") != payload["account_id"]:
                    raise err("forbidden", "Email response contains a message outside the selected Gmail account.")
        return code, body

    @staticmethod
    def _file_parts(payload: dict) -> list:
        """Multipart file fields for the message's attachments (Unipile takes
        the bytes under repeated "attachments" parts)."""
        return [("attachments", (a["filename"], attachments.content(a), a["content_type"]))
                for a in payload.get("attachments") or []]

    def _execute_message(self, payload: dict) -> tuple[int, dict]:
        account_id = payload["account_id"]
        files = self._file_parts(payload)
        if payload["chat_id"]:
            code, chat, owner = self._owned_chat(payload["chat_id"])
            if code >= 400:
                return code, chat
            fields = [("account_id", (None, owner)), ("text", (None, payload["text"]))] + files
            code, body = self._call("POST", f"/chats/{payload['chat_id']}/messages", files=fields)
            return code, {**body, "chat_id": payload["chat_id"]}
        api = payload.get("api") or "classic"
        code, body, provider_id = self._product_id(account_id, payload["identifier"], api)
        if not provider_id:
            return (code if code >= 400 else 404), {**(body or {"detail": "profile not found"}), "_stage": "lookup", "_api": api}
        fields = [("account_id", (None, account_id)), ("attendees_ids", (None, provider_id)), ("text", (None, payload["text"]))]
        if payload.get("subject"):
            fields.append(("subject", (None, str(payload["subject"])[:200])))
        if api != "classic":
            fields.append(("linkedin[api]", (None, api)))
        elif payload.get("inmail"):
            fields.append(("linkedin[api]", (None, "classic")))
            fields.append(("linkedin[inmail]", (None, "true")))
        code, body = self._call("POST", "/chats", files=fields + files)
        return code, {**body, "_provider_id": provider_id, "_api": api}

    def _execute_comment(self, payload: dict) -> tuple[int, dict]:
        """Read the post first: its social_id is the only id the comment route
        takes, and it says whether comments are open before anything is sent."""
        account_id = payload["account_id"]
        code, post = self._call("GET", f"/posts/{payload['post_ref']}", params={"account_id": account_id})
        if code >= 400:
            return code, {**post, "_stage": "lookup"}
        social_id = str(post.get("social_id") or "")
        if not social_id:
            return 404, {"detail": "post not found", "_stage": "lookup"}
        perms = post.get("permissions") if isinstance(post.get("permissions"), dict) else {}
        if perms.get("can_post_comments") is False:
            return 422, {"type": "comments_disabled", "detail": "comments are turned off on this post",
                         "_stage": "lookup", "_post": post}
        fields = [("account_id", (None, account_id)), ("text", (None, payload["text"]))]
        if payload.get("comment_id"):
            fields.append(("comment_id", (None, payload["comment_id"])))
        code, body = self._call("POST", f"/posts/{social_id}/comments", files=fields)
        return code, {**body, "_post": post, "_social_id": social_id, "_reply_to": payload.get("comment_id") or ""}

    def _execute_post(self, payload: dict) -> tuple[int, dict]:
        """Publish, then read the post back for its public link. A company
        page named by URL or slug is resolved to its organization id first,
        with this account's session: nothing is published when it is unknown."""
        account_id, ref = payload["account_id"], payload.get("as_company") or ""
        org_id, page = (ref, {}) if ref.isdigit() else ("", {})
        if ref and not org_id:
            code, page = self._call("GET", f"/linkedin/company/{ref}", params={"account_id": account_id})
            if code >= 400:
                return code, {**page, "_stage": "company", "_company": ref}
            org_id = str(page.get("id") or "")
            if not org_id.isdigit():
                return 404, {"detail": "company page not found", "_stage": "company", "_company": ref}
        fields = [("account_id", (None, account_id)), ("text", (None, payload["text"]))]
        if payload.get("link"):
            fields.append(("external_link", (None, payload["link"])))
        if org_id:
            fields.append(("as_organization", (None, org_id)))
        code, body = self._call("POST", "/posts", files=fields + self._file_parts(payload))
        body = {**body, "_as_company": org_id, "_company_name": str(page.get("name") or "")}
        post_id = str(body.get("post_id") or "")
        if code < 400 and post_id:
            try:
                seen, post = self._call("GET", f"/posts/{path_id(post_id, 'post_id')}", params={"account_id": account_id})
            except Exception:
                seen, post = 0, {}
            if seen == 200 and isinstance(post, dict):
                body["_post"] = post
        return code, body

    def _execute_messages(self, payload: dict, net: dict | None = None) -> tuple[int, dict]:
        params: dict = {"limit": payload["limit"]}
        if payload.get("after"):
            params["after"] = str(payload["after"])
        if payload.get("cursor"):
            params["cursor"] = str(payload["cursor"])
        if payload["chat_id"]:
            code, chat, owner = self._owned_chat(payload["chat_id"], net)
            if code >= 400:
                return code, chat
            if net == NETWORKS["whatsapp"] and owner != payload["account_id"]:
                raise err("forbidden", "chat_id does not belong to the selected WhatsApp account.")
            code, body = self._call("GET", f"/chats/{payload['chat_id']}/messages", params=params)
            if code < 400:
                acode, attendees = self._call("GET", f"/chats/{payload['chat_id']}/attendees")
                body = {**body, "_attendees": _attendee_map(attendees) if acode < 400 else {}}
            return code, {**body, "_chat_id": payload["chat_id"]}
        params["account_id"] = payload["account_id"]
        if payload.get("unread"):
            params["unread"] = "true"
        code, body = self._call("GET", "/chats", params=params)
        if code < 400 and body.get("items"):
            acode, attendees = self._call("GET", "/chat_attendees",
                                          params={"account_id": payload["account_id"], "limit": 250})
            people = _attendee_map(attendees) if acode < 400 else {}
            items = self._fill_chats([c for c in body["items"] if isinstance(c, dict)], people)
            body = {**body, "items": items, "_attendees": people}
        return code, body

    def _fill_chats(self, chats: list[dict], people: dict) -> list[dict]:
        """What the chat list leaves out, read per chat. Unipile's chat rows
        carry no last message, and the account's attendee list (one page of
        250) misses most people on a large network: an account with thousands
        of contacts showed 50 chats as "LinkedIn member" with no text. Each
        chat missing either gets its own attendees and its newest message,
        eight at a time under a deadline; whatever does not come back in time
        stays blank, as before."""
        def one(chat: dict) -> tuple[dict, dict]:
            chat_id = str(chat.get("id") or "")
            found: dict = {}
            if not chat_id:
                return chat, found
            if str(chat.get("attendee_provider_id") or "") not in people:
                acode, attendees = self._call("GET", f"/chats/{chat_id}/attendees")
                if acode < 400:
                    found = _attendee_map(attendees)
            if not isinstance(chat.get("last_message"), dict):
                mcode, messages = self._call("GET", f"/chats/{chat_id}/messages", params={"limit": 1})
                newest = (messages.get("items") or [None])[0] if mcode < 400 and isinstance(messages, dict) else None
                if isinstance(newest, dict):
                    chat = {**chat, "last_message": {"text": newest.get("text") or "",
                                                     "is_sender": bool(newest.get("is_sender"))}}
            return chat, found

        todo = [i for i, c in enumerate(chats)
                if not isinstance(c.get("last_message"), dict)
                or str(c.get("attendee_provider_id") or "") not in people]
        if not todo:
            return chats
        out = list(chats)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=CHAT_FILL_WORKERS)
        try:
            futures = {pool.submit(one, chats[i]): i for i in todo}
            done, _ = concurrent.futures.wait(futures, timeout=CHAT_FILL_DEADLINE_S)
            for future in done:
                if future.exception() is None:
                    chat, found = future.result()
                    out[futures[future]] = chat
                    people.update({k: v for k, v in found.items() if not v.get("is_self")})
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return out

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail, kind = _detail(body), _code(body)
        net, action = network(capability), capability.split(".", 1)[1]
        label, key = net["label"], net["kind"].split("_", 1)[0]
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="unipile timed out")
        if kind == "cannot_resend_yet" and action == "invite":
            return Outcome("no_match", billable=False,
                           detail=f"cannot_resend_yet: {detail or 'an invitation to this person was withdrawn recently'}. "
                                  "LinkedIn blocks a new one for a few weeks; skip them and keep going.")
        if code == 429 or kind == "limit_exceeded":
            pacing = ""
            if action == "invite":
                pacing = f" {INVITE_NOTE_QUOTA}" if body.get("_noted") and not body.get("_premium") else f" {INVITE_PACING}"
            return Outcome("provider_rate_limited", billable=False, detail=f"{label} limit: {detail or kind}.{pacing}")
        if (code == 401 and kind in ("disconnected_account", "expired_credentials")) \
                or (code in (401, 403) and body.get("_account_status") == DROPPED):
            return Outcome("provider_error", billable=False, detail=reconnect_note(net, body.get("_account")))
        if action == "comment" and body.get("_stage") == "lookup":
            if kind == "comments_disabled":
                return Outcome("no_match", billable=False, detail="comments_disabled: the author turned comments off on this post; skip it.")
            if code in (403, 404):
                return Outcome("no_match", billable=False,
                               detail=f"post not found: {detail or kind}. It was deleted, or this account cannot open it "
                                      "(a private group, a blocked author); skip it.")
        if action == "post" and body.get("_stage") == "company" and code in (403, 404, 422):
            return Outcome("no_match", billable=False,
                           detail=f"company page not found: {body.get('_company') or 'as_company'} is not a LinkedIn page "
                                  "this account can open. Nothing was published; check the page's URL.")
        if action == "post" and body.get("_as_company") and code in (403, 422):
            return Outcome("provider_error", billable=False,
                           detail=f"LinkedIn refused the post as that company page: {detail or kind}. The connected "
                                  "account has to be an admin of the page (super admin or content admin). Nothing was published.")
        product = MESSAGE_APIS.get(body.get("_api"), MESSAGE_APIS["classic"])[0]
        if capability == "linkedin.message" and kind in ("feature_not_subscribed", "subscription_required"):
            return Outcome("provider_error", billable=False,
                           detail=f"this LinkedIn account has no {product} subscription to send through. {INMAIL_CREDITS}")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail=f"unipile rejected the request: {detail or 'credentials or plan'}")
        if code == 404:
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "not found")
        if code == 422 and action in ("invite", "message"):
            if kind in ("already_connected", "already_invited_recently", "invalid_recipient", "recipient_unreachable"):
                return Outcome("no_match", billable=False, detail=f"{kind}: {detail}" if detail else kind)
            if kind == "insufficient_credits" and capability == "linkedin.message":
                return Outcome("provider_error", billable=False,
                               detail=f"LinkedIn refused the InMail: this account has no {product} InMail credits left. {INMAIL_CREDITS}")
            return Outcome("provider_error", billable=False, detail=f"{label} refused the send: {detail or kind}")
        if code == 400 and action == "invite" and "character limit" in (detail or "").lower():
            return Outcome("provider_error", billable=False,
                           detail=f"{label} refused the note as too long: {MAX_NOTE_FREE} characters without Premium, "
                                  f"{MAX_NOTE} with it. Shorten the message and send again.")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"unipile HTTP {code}: {detail or kind}")
        if action == "accounts":
            return Outcome("succeeded", billable=False, detail="" if body.get("count") else "no connected account")
        if capability == "linkedin.invitations_sent":
            return Outcome("succeeded", billable=False, detail="" if body.get("_complete") else "more pending invitations than one check reads")
        if action == "account":
            if body.get("url"):
                return Outcome("succeeded", billable=False, detail="connect link issued")
            if body.get("id"):
                return Outcome("succeeded", billable=False, detail="" if body.get("_created") else "status check")
            return Outcome("provider_error", billable=False, detail="unipile returned no account")
        if action == "profile":
            return Outcome("succeeded", billable=True) if body.get("provider_id") else Outcome(
                "no_match", billable=bool(billing.get("bill_on_no_match")), detail="profile not found")
        if capability == "linkedin.search":
            items = body.get("items")
            if isinstance(items, list) and items:
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail="no people matched")
        if capability == "linkedin.invite":
            return Outcome("succeeded", billable=True) if body.get("invitation_id") else Outcome(
                "provider_error", billable=False, detail="unipile returned no invitation id")
        if action == "message":
            return Outcome("succeeded", billable=True) if (body.get("message_id") or body.get("chat_id")) else Outcome(
                "provider_error", billable=False, detail="unipile returned no message id")
        if action == "comment":
            return Outcome("succeeded", billable=True) if _commented(body) else Outcome(
                "provider_error", billable=False, detail="unipile returned no comment id")
        if action == "post":
            return Outcome("succeeded", billable=True, detail="" if body.get("post_id") else "accepted; LinkedIn is still publishing it") \
                if _posted(body) else Outcome("provider_error", billable=False, detail="unipile returned no post id")
        if capability == "gmail.send":
            return Outcome("succeeded", billable=True) if body.get("tracking_id") else Outcome(
                "provider_error", billable=False, detail="unipile returned no email tracking id")
        if capability == "gmail.messages" and body.get("_single_email"):
            return Outcome("succeeded", billable=True) if body.get("id") else Outcome("no_match", billable=False)
        items = body.get("items")
        if isinstance(items, list) and items:
            return Outcome("succeeded", billable=True)
        if action == "messages" and isinstance(items, list) and not body.get("_chat_id"):
            return Outcome("succeeded", billable=True, detail="no conversations matched")
        return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail="no conversations yet")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if response.status_code >= 400:
            return 0, "estimated"
        b = response.payload
        action = capability.split(".", 1)[1]
        if action in ("account", "accounts", "invitations_sent"):
            return 0, "estimated"
        if action == "invite":
            return (round(ACTION_USD * 1_000_000) if b.get("invitation_id") else 0), "estimated"
        if action == "message":
            return (round(ACTION_USD * 1_000_000) if (b.get("message_id") or b.get("chat_id")) else 0), "estimated"
        if action == "comment":
            return (round(ACTION_USD * 1_000_000) if _commented(b) else 0), "estimated"
        if action == "post":
            return (round(ACTION_USD * 1_000_000) if _posted(b) else 0), "estimated"
        if capability == "gmail.send":
            return (round(ACTION_USD * 1_000_000) if b.get("tracking_id") else 0), "estimated"
        return 0, "estimated"

    @staticmethod
    def _person(item: dict) -> dict:
        pid = item.get("provider_id") or item.get("id") or ""
        public = item.get("public_identifier") or ""
        name = item.get("name") or " ".join(x for x in (item.get("first_name"), item.get("last_name")) if x)
        return {"provider_id": pid, "public_identifier": public,
                "profile_url": item.get("profile_url") or (f"https://www.linkedin.com/in/{public}" if public else ""),
                "name": name, "headline": item.get("headline") or "", "location": item.get("location") or "",
                "degree": degree(item.get("network_distance"))}

    @staticmethod
    def _instagram_profile(b: dict) -> dict:
        """One Instagram account as the connected account sees it, in the same
        vocabulary as social.profile (name, handle, bio, followers, website,
        links, domain, email) plus what only a signed-in lookup gives: the
        business contact block, the follow relationship, and messaging_id."""
        handle = b.get("public_identifier") or ""
        bio = str(b.get("biography") or "")
        biz = b.get("business") if isinstance(b.get("business"), dict) else {}
        rel = b.get("relationship_status") if isinstance(b.get("relationship_status"), dict) else {}
        out = {"provider_id": str(b.get("provider_id") or ""), "messaging_id": str(b.get("provider_messaging_id") or ""),
               "handle": handle, "profile_url": f"https://www.instagram.com/{handle}/" if handle else "",
               "name": b.get("full_name") or "", "bio": bio[:1000], "category": b.get("category") or biz.get("category") or "",
               "followers": b.get("followers_count"), "following": b.get("following_count"), "posts": b.get("posts_count"),
               "verified": bool(b.get("is_verified")), "private": bool(b.get("is_private")),
               "profile_type": str(b.get("profile_type") or "").lower(),
               "is_business": bool(biz) or str(b.get("profile_type") or "").upper() in ("BUSINESS", "CREATOR"),
               "following_them": bool(rel.get("following")), "follows_you": bool(rel.get("followed_by")),
               "mutual_followers": b.get("mutual_followers_count")}
        out.update(own_links(b.get("external_links"), (handle, b.get("full_name"))))
        email = str(biz.get("email") or "").strip().lower() or email_in(bio)
        if email:
            out["email"] = email
        if biz.get("phone_number"):
            out["phone"] = str(biz["phone_number"])
        address = ", ".join(str(biz[k]) for k in ("address_street", "address_city", "address_zipcode") if biz.get(k))
        if address:
            out["address"] = address
        out["note"] = ("messaging_id is what instagram.message needs to open a new chat; a first message to an account that "
                       "does not follow you lands in their requests folder. " + IG_LIMITS_NOTE)
        return out

    @staticmethod
    def _invitations_sent(b: dict, now: datetime | None = None) -> dict:
        """The pending invitations counted against LinkedIn's caps. Accepted,
        declined-and-hidden and withdrawn invitations leave the list, so every
        count is a floor on what the account sent; the remaining figures are
        the most it should send, never a promise LinkedIn will take them."""
        now = now or datetime.now(timezone.utc)
        rows = []
        for item in b.get("items") or []:
            when = sent_at(item, now)
            public = item.get("invited_user_public_id") or ""
            rows.append({"name": item.get("invited_user") or "", "provider_id": item.get("invited_user_id") or "",
                         "public_identifier": public,
                         "profile_url": f"https://www.linkedin.com/in/{public}" if public else "",
                         "headline": item.get("invited_user_description") or "",
                         "sent_at": when.isoformat(timespec="seconds").replace("+00:00", "Z") if when else "",
                         "sent_label": item.get("date") or "", "note": str(item.get("invitation_text") or "")[:300],
                         "_when": when})
        day = sum(1 for r in rows if r["_when"] and r["_when"] >= now - timedelta(hours=24))
        sent_today = sum(1 for r in rows if r["_when"] and r["_when"] >= pacing.day_start(now))
        resets = pacing.day_start(now) + timedelta(days=1)
        week = sum(1 for r in rows if r["_when"] and r["_when"] >= now - timedelta(days=7))
        noted_month = sum(1 for r in rows if r["note"] and r["_when"] and r["_when"] >= now - timedelta(days=30))
        undated = sum(1 for r in rows if not r["_when"])
        premium = bool(b.get("_premium"))
        cap = int(b.get("_daily_cap") or DAILY_INVITES)
        today = max(0, min(cap - sent_today, WEEKLY_INVITES - week))
        recent = sorted((r for r in rows if r["_when"] and r["_when"] >= now - timedelta(days=7)),
                        key=lambda r: r["_when"], reverse=True)[:100]
        complete = bool(b.get("_complete"))
        if today == 0:
            step = (f"No headroom: {sent_today} invitations today and {week} in the last 7 days against "
                    f"{cap} a day on RouterGrowth and roughly {WEEKLY_INVITES} a week on LinkedIn. Send nothing now; "
                    + ("the day starts again at 00:00 UTC." if sent_today >= cap else
                       "the week frees up as its oldest invitations pass 7 days."))
        else:
            step = (f"Send at most {today} invitations now (this account's cap is {cap} a day on RouterGrowth), spaced "
                    "at random intervals, and stop at the first provider_rate_limited. Start lower on a new or quiet "
                    "account (5 to 10 a day).")
        if not premium:
            left = max(0, NOTE_QUOTA_FREE - noted_month)
            step += (f" No Premium on this account: about {NOTE_QUOTA_FREE} invitations with a note a month, "
                     + (f"{left} left (pending ones with a note in the last 30 days: {noted_month}); the rest go without `message`."
                        if left else f"{noted_month} pending with a note in the last 30 days, so send without `message` until next month."))
        if undated:
            step += f" {undated} pending invitations carry no readable date and are not in the counts."
        if not complete:
            step += f" The account has more than {len(rows)} pending invitations: only the first {len(rows)} were read."
        if len(rows) >= 500:
            step += (" A pile of hundreds of unanswered invitations makes LinkedIn stricter: withdraw the oldest ones "
                     "(My Network, Manage, Sent) before sending more.")
        return {"account_id": b.get("_account_id") or "", "pending": len(rows), "sent_today": sent_today,
                "resets_at": resets.isoformat(timespec="seconds").replace("+00:00", "Z"), "last_24h": day, "last_7d": week,
                "noted_last_30d": noted_month, "premium": premium,
                "noted_monthly_cap": None if premium else NOTE_QUOTA_FREE,
                "undated": undated, "daily_cap": cap, "weekly_cap": WEEKLY_INVITES,
                "remaining_today": today, "remaining_this_week": max(0, WEEKLY_INVITES - week), "complete": complete,
                "invitations": [{k: v for k, v in r.items() if k != "_when"} for r in recent],
                "next_step": step,
                "note": ("Counts are a floor: LinkedIn drops accepted and withdrawn invitations from the pending list, and "
                         "its caps are unpublished and lower on new accounts. Invitations sent by hand on LinkedIn show here and count against the same caps.")}

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        net, action = network(capability), capability.split(".", 1)[1]
        label, key = net["label"], net["kind"].split("_", 1)[0]
        if action == "accounts":
            out = {k: b[k] for k in ("accounts", "count", "total", "next_step") if k in b}
            if b.get("_plan_note") and "next_step" in out:
                out["next_step"] = f"{out['next_step']} {b['_plan_note']}"
            return out
        if action == "account":
            listing = b.get("_accounts") or {}
            others = [r for r in listing.get("accounts") or []
                      if (r["connected"] or r["status"] == "CONNECTING") and r["name"] != b.get("_label")]
            if b.get("url"):
                reconnect = b.get("_status") == "RECONNECT"
                step = (f"The session expired: open connect_url and sign in again, then run {key}.account to confirm. {RECONNECT_BILLING}"
                        if reconnect else
                        f"Open connect_url: the account holder signs in to {label} on Unipile's hosted page "
                        f"(RouterGrowth never sees the password). Then run {key}.account again with the same name.")
                if others and not reconnect:
                    names = ", ".join(f"\"{r['name']}\" ({r['profile_url'] or r['account_id']})" for r in others)
                    step = (f"This workspace already has {len(others)} connected {label} account(s): {names}. Sends use "
                            f"{'it when account_id is omitted' if len(others) == 1 else 'account_id=<name> to pick one'}; "
                            f"only open connect_url if you really want a second account under \"{b.get('_label')}\". " + step)
                dropped = [r["name"] for r in listing.get("accounts") or [] if r["status"] == DROPPED and r["name"] != b.get("_label")]
                if dropped and not reconnect:
                    names = ", ".join(f'"{n}"' for n in dropped)
                    step = (f"{names} lost its sign-in: to bring it back, run {key}.account with that name instead. "
                            f"{RECONNECT_BILLING} Only open connect_url for a different {label} account. " + step)
                if b.get("_trial") and b.get("_plan_note"):
                    step = f"{step} {b['_plan_note']}"
                return {"account_id": b.get("reconnect_account") or "", "name": b.get("_label") or "", "status": b["_status"],
                        "connected": False, "created": False, "connect_url": b["url"], "expires_at": b.get("_expires_at") or "",
                        "accounts": listing.get("accounts") or [], "count": listing.get("count") or 0, "next_step": step}
            status = b.get("_status") or "OK"
            meta = self._meta(b, status)
            out = {"account_id": b.get("id") or "", "name": b.get("_label") or "", "status": status, "connected": status == "OK",
                   "created": bool(b.get("_created")), "username": meta["username"], "public_identifier": meta["public_identifier"],
                   "profile_url": net["profile_url"].format(meta["public_identifier"]) if meta["public_identifier"] else "",
                   "premium": meta["premium"], "connected_at": meta["connected_at"], "connect_url": "", "expires_at": "",
                   "accounts": listing.get("accounts") or [], "count": listing.get("count") or 0}
            link = b.get("_reconnect") or {}
            if link.get("url"):
                out["connect_url"], out["expires_at"] = link["url"], link.get("_expires_at") or ""
                out["next_step"] = f"The {label} session dropped: open connect_url and sign in again, then run {key}.account to confirm. {RECONNECT_BILLING}"
            elif status == "OK":
                pick = (f"Pass account_id=\"{out['name']}\" (this workspace has {len(others) + 1} connected accounts). "
                        if others else "")
                out["next_step"] = "Connected. " + pick + net["sends"] + " " + net["limits"]
                mine = next((r for r in listing.get("accounts") or [] if r["name"] == out["name"]), {})
                out["charged_through"] = mine.get("charged_through") or ""
                if mine.get("trial_until"):
                    out["trial_until"] = mine["trial_until"]
                    out["next_step"] += f" {b.get('_plan_note') or ''}".rstrip()
                if mine.get("unpaid_since"):
                    out["next_step"] += " The monthly rental is unpaid: top up the wallet and it is charged within the hour."
            elif status == "CONNECTING":
                out["next_step"] = f"Unipile is still syncing the account; run {key}.account again in a minute."
            else:
                out["next_step"] = (f"Account status {status}: run {key}.account again; if it persists, remove the account under "
                                   "Connected accounts in the RouterGrowth dashboard and connect it again: the days already "
                                   "paid carry over.")
            return out
        if capability == "instagram.profile":
            return self._instagram_profile(b)
        if capability == "whatsapp.profile":
            return {"provider_id": b.get("provider_id") or "", "name": b.get("name") or "",
                    "phone": b.get("phone_number") or b.get("public_identifier") or "",
                    "picture_url": b.get("profile_picture_url") or ""}
        if capability == "whatsapp.message":
            return {"chat_id": b.get("chat_id") or "", "message_id": b.get("message_id") or "",
                    "provider_id": b.get("_provider_id") or ""}
        if capability == "gmail.send":
            return {"tracking_id": b.get("tracking_id") or "", "provider_id": b.get("provider_id") or "",
                    "note": "Read gmail.messages to find the email's message_id for subsequent replies."}
        if capability == "gmail.messages":
            items = [b] if b.get("_single_email") else b.get("items") or []
            messages = [{"message_id": m.get("id") or "", "provider_id": m.get("provider_id") or "",
                         "account_id": m.get("account_id") or "", "thread_id": m.get("thread_id") or "",
                         "from": m.get("from_attendee") or {}, "to": m.get("to_attendees") or [],
                         "cc": m.get("cc_attendees") or [], "subject": m.get("subject") or "",
                         "text": m.get("body_plain") or "", "html": m.get("body") or "",
                         "sent_at": m.get("date") or "", "has_attachments": bool(m.get("has_attachments"))}
                        for m in items if isinstance(m, dict)]
            return {"messages": messages, "count": len(messages), "cursor": b.get("cursor") or ""}
        if capability == "instagram.message":
            return {"chat_id": b.get("chat_id") or "", "message_id": b.get("message_id") or "",
                    "messaging_id": b.get("_messaging_id") or "", "provider_id": b.get("_provider_id") or "",
                    "handle": b.get("_handle") or "",
                    "note": "Replies arrive in instagram.messages (pass chat_id to read the thread). " + IG_LIMITS_NOTE}
        if capability == "linkedin.profile":
            person = self._person(b)
            jobs = [{"company": j.get("company") or "", "position": j.get("position") or "", "start": j.get("start") or "",
                     "end": j.get("end") or "", "current": j.get("end") in (None, "")}
                    for j in (b.get("work_experience") or [])[:5] if isinstance(j, dict)]
            return {**person, "first_name": b.get("first_name") or "", "last_name": b.get("last_name") or "",
                    "summary": str(b.get("summary") or "")[:1000], "is_open_profile": bool(b.get("is_open_profile")),
                    "is_premium": bool(b.get("is_premium")), "connections_count": b.get("connections_count"),
                    "follower_count": b.get("follower_count"), "work_experience": jobs,
                    "skills": [s.get("name") if isinstance(s, dict) else s for s in (b.get("skills") or [])[:20]],
                    "connected": degree(b.get("network_distance")) == 1}
        if capability == "linkedin.search":
            people = [self._person(i) for i in (b.get("items") or []) if isinstance(i, dict)]
            out = {"people": people, "cursor": b.get("cursor") or "", "provider_items": len(people)}
            dropped = b.get("_dropped") or {}
            if dropped:
                what = "; ".join(f"{k}: {', '.join(v)}" for k, v in dropped.items())
                out["dropped_filters"] = dropped
                out["note"] = (f"No LinkedIn id matched {what}, so the search ran without that filter. Pass the id "
                               "from LinkedIn, a broader or more exact place name (\"London, England, United Kingdom\"), "
                               "or put the place in keywords.")
            return out
        if capability == "linkedin.invitations_sent":
            return self._invitations_sent(b)
        if capability == "linkedin.invite":
            return {"invitation_id": b.get("invitation_id") or "", "provider_id": b.get("_provider_id") or "",
                    "usage": b.get("usage"), "note": "Acceptance shows as degree 1 on linkedin.profile; a reply lands in linkedin.messages. " + LIMITS_NOTE}
        if capability == "linkedin.message":
            return {"chat_id": b.get("chat_id") or "", "message_id": b.get("message_id") or "",
                    "provider_id": b.get("_provider_id") or "", "note": "Replies arrive in linkedin.messages (pass chat_id to read the thread)."}
        if capability == "linkedin.comment":
            return {"comment_id": b.get("comment_id") or "", "post_id": b.get("_social_id") or "",
                    "reply_to": b.get("_reply_to") or "", **_post_summary(b.get("_post") or {}),
                    "note": ("Replies to your comment show on the post (social.comments with the post's url reads them); "
                             "linkedin.comment with this comment_id answers in the same thread. " + COMMENT_NOTE)}
        if capability == "linkedin.post":
            post = b.get("_post") if isinstance(b.get("_post"), dict) else {}
            return {"post_id": str(b.get("post_id") or ""), "post_url": str(post.get("share_url") or "").split("?", 1)[0],
                    "status": "published" if b.get("post_id") else "processing", "draft_id": str(b.get("draft_id") or ""),
                    "as_company": b.get("_as_company") or "", "company_name": b.get("_company_name") or "",
                    "note": ("Comments under it read with social.comments and the post's url; reply to one with "
                             "linkedin.comment and its comment_id. " + POST_NOTE)}
        rows = []
        if b.get("_chat_id"):
            for m in b.get("items") or []:
                if not isinstance(m, dict):
                    continue
                who = (b.get("_attendees") or {}).get(str(m.get("sender_id") or ""), {})
                rows.append({"message_id": m.get("id") or "", "chat_id": m.get("chat_id") or b["_chat_id"],
                             "text": str(m.get("text") or "")[:2000], "sent_by_me": bool(m.get("is_sender")),
                             "sender_id": m.get("sender_id") or "", "sender_name": who.get("name") or "",
                             "sender_profile_url": who.get("profile_url") or "",
                             "sender_picture_url": who.get("picture_url") or "",
                             "seen": bool(m.get("seen")), "sent_at": m.get("timestamp") or ""})
            return {"chat_id": b["_chat_id"], "messages": rows, "cursor": b.get("cursor") or "", "provider_items": len(rows)}
        for c in b.get("items") or []:
            if not isinstance(c, dict):
                continue
            last = c.get("last_message") if isinstance(c.get("last_message"), dict) else {}
            who = (b.get("_attendees") or {}).get(str(c.get("attendee_provider_id") or ""), {})
            rows.append({"chat_id": c.get("id") or "", "name": c.get("name") or who.get("name") or "",
                         "attendee_provider_id": c.get("attendee_provider_id") or "",
                         "profile_url": who.get("profile_url") or "", "headline": who.get("headline") or "",
                         "picture_url": who.get("picture_url") or "",
                         "last_from_me": bool(last.get("is_sender")) if "is_sender" in last else None,
                         "degree": who.get("degree"),
                         "unread_count": c.get("unread_count") or 0, "last_message_at": c.get("timestamp") or "",
                         "last_message": str(last.get("text") or "")[:500], "archived": bool(c.get("archived"))})
        note = ("Pass chat_id to read a thread (messages carry sender_name); unread=true lists only "
                "conversations with new replies, and an empty list means none. ")
        if key == "linkedin":
            note += "Acceptance of an invitation shows as degree 1 on linkedin.profile, not here."
        elif key == "instagram":
            note += "A first message you sent sits in the other person's requests folder until they open it."
        return {"chats": rows, "cursor": b.get("cursor") or "", "provider_items": len(rows), "note": note}
