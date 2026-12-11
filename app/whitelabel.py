"""No RouterGrowth brand for the customers of a partner product (a partner product)."""

import re
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from .config import get_settings
from .errors import err
from .models import ApiKey, Organization

LABEL = "a partner product"
SERVER_INFO = {"name": "gtm-data", "title": "GTM data", "version": "0.1.0"}
CONNECT_CAPABILITIES = ("linkedin.account", "gmail.account", "instagram.account")

_KNOWN = [
    (r"\s*\(per client: https?://\S*routergrowth\.com\S*\)", ""),
    (r"\s*No key yet\? The user can mint one at \S+ \(docs: \S+\)\.", ""),
    (r"routergrowth inspect -c (\S+)", r"inspect capability \1"),
    (r"routergrowth inspect -p (\S+) -e (\S+)", r"inspect provider \1, endpoint \2"),
    (r", `routergrowth features --enable tables`, or the dashboard; see https?://\S+?\.(?=\s|$)", "."),
    (r" See https?://\S+?/docs/api/tables\.(?=\s|$)", ""),
    (r"Verify your email to start running calls: open the dashboard \([^)]*\), click Send code and enter "
     r"the code we email you\.", "The account owner has not verified their email yet, so calls are paused."),
    (r"\s*Choose it at https?://\S+; nothing was run or charged\.", " Nothing was run or charged."),
    (r"Lower max_cost or top up at /v1/wallet/topups/checkout\.",
     "Lower max_cost, or add funds to the workspace before this call."),
    (r"Top up at /v1/wallet/topups/checkout\.", "The workspace needs funds before this call."),
    (r" \(sign in at https?://\S+/dashboard\)", ""),
    (r"\s*Sign in at https?://\S+/dashboard to create a new one\.", ""),
    (r"write to hello@routergrowth\.com", "contact support"),
    (r" \((?:https?://)?(?:www\.)?routergrowth\.com/privacy\)", ""),
    (r"Request a new one on routergrowth\.com/privacy/opt-out\.", "Request a new one."),
    (r"RouterGrowth wallet credit", "Wallet credit"),
    (r"the RouterGrowth catalog", "the catalog"),
    (r"Tell RouterGrowth what", "Report what"),
    (r"\s+on RouterGrowth\b", ""),
    (r"\bthrough RouterGrowth\b", "through this service"),
    (r"\bRouterGrowth never sees\b", "this service never sees"),
    (r"\bRouterGrowth sends at most\b", "This service sends at most"),
    (r"\bRouterGrowth is one API\b", "This service is one API"),
    (r"\bif RouterGrowth registered\b", "if this service registered"),
    (r"\bfrom RouterGrowth\b", "from this service"),
    (r"\bthe RouterGrowth mock provider\b", "a mock provider"),
]
_ANY = [
    (r"\s*\(\s*(?:docs:\s*)?https?://(?:[\w-]+\.)*routergrowth\.com[^\s)]*\)", ""),
    (r"https?://(?:[\w-]+\.)*routergrowth\.com[^\s)\"']*", ""),
    (r"hello@routergrowth\.com", "support"),
    (r"\b(?:[\w-]+\.)*routergrowth\.com(?:/[^\s)\"']*)?", ""),
    (r"\bRouterGrowth's\b", "this service's"),
    (r"(^|[.!?:]\s+|\n)RouterGrowth\b", r"\1This service"),
    (r"\bRouterGrowth\b", "this service"),
]
_KNOWN = [(re.compile(p), r) for p, r in _KNOWN]
_ANY = [(re.compile(p), r) for p, r in _ANY]
_TIDY = [(re.compile(r"\(\s*\)"), ""), (re.compile(r"[ \t]{2,}"), " "), (re.compile(r"[ \t]+([.,;])"), r"\1")]
DATA_KEYS = frozenset({"result", "data", "rows", "new", "changed"})


def applies(auth) -> bool:
    """A partner's key, or any credential of a workspace a partner created."""
    return bool((auth.api_key is not None and auth.api_key.minted_by_org_id)
                or auth.organization.provisioned_by_org_id)


def key_applies(db: Session, key: ApiKey | None) -> bool:
    """applies() for a key that did not authenticate (revoked, expired)."""
    if key is None:
        return False
    if key.minted_by_org_id:
        return True
    org = db.get(Organization, key.organization_id)
    return bool(org and org.provisioned_by_org_id)


def scrub_text(text: str, data: bool = False) -> str:
    out = text
    for pattern, repl in _KNOWN if data else _KNOWN + _ANY:
        out = pattern.sub(repl, out)
    if out == text:
        return text
    for pattern, repl in _TIDY:
        out = pattern.sub(repl, out)
    return out.strip() if text == text.strip() else out


def scrub(value, data: bool = False):
    """value with every string scrubbed; under DATA_KEYS only our known sentences."""
    if isinstance(value, str):
        return scrub_text(value, data)
    if isinstance(value, dict):
        return {k: scrub(v, data or k in DATA_KEYS) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, data) for v in value]
    return value


def return_origins() -> set[str]:
    return {o.strip().rstrip("/").lower() for o in get_settings().partner_return_origins.split(",") if o.strip()}


def check_return_url(url: str) -> None:
    """Where a partner workspace's hosted sign-in sends the person back: one of
    PARTNER_RETURN_ORIGINS, over https (a listed localhost origin may be
    plain http, for local development)."""
    parts = urlsplit(url.strip())
    origin = f"{parts.scheme}://{parts.netloc}".lower()
    local = parts.hostname in ("localhost", "127.0.0.1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise err("invalid_request", "return_url must be an https URL.")
    if origin not in return_origins():
        raise err("invalid_request", "return_url must be on one of this workspace's allowed origins.")
