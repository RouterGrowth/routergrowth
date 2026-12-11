"""Where a workspace came from: the first touch its browser recorded on the
site (the referring host, UTM tags, a referral code, the landing page), sent
with the signup and stored on the organization. The channel is derived here,
once, so /admin can count signups and deposits by source. Channel keys match
the onboarding answers (app/onboarding.py SOURCES) where both exist, so the
measured source and the self-reported one compare directly."""
import re

from pydantic import BaseModel, Field

from .models import Organization

CHANNELS = [
    ("search", "Search"),
    ("ai_assistant", "AI assistants"),
    ("x", "X"),
    ("linkedin", "LinkedIn"),
    ("demo_video", "Prospect demo videos"),
    ("referral", "Referral links"),
    ("other_site", "Other sites"),
    ("direct", "Direct"),
    ("unknown", "Not recorded"),
]

_AI = ("chatgpt", "openai", "perplexity", "gemini", "claude", "copilot", "grok")
_SEARCH = ("google", "bing", "duckduckgo", "ecosia", "yandex", "brave", "kagi")
_X_HOSTS = ("t.co", "x.com", "twitter.com")
_X_SOURCES = ("x", "twitter", "t.co", "x.com", "twitter.com")
_LINKEDIN = ("linkedin", "lnkd.in")


class FirstTouch(BaseModel):
    """What the site stored on the visitor's first page view. Every field is
    the browser's word: good for counting, never for granting anything."""
    referrer: str | None = Field(default=None, max_length=120)
    utm_source: str | None = Field(default=None, max_length=120)
    utm_medium: str | None = Field(default=None, max_length=120)
    utm_campaign: str | None = Field(default=None, max_length=120)
    utm_content: str | None = Field(default=None, max_length=120)
    utm_term: str | None = Field(default=None, max_length=120)
    ref: str | None = Field(default=None, max_length=64)
    landing: str | None = Field(default=None, max_length=200)
    at: str | None = Field(default=None, max_length=40)
    twclid: str | None = Field(default=None, max_length=200)
    x_refused: str | None = Field(default=None, max_length=1)
    datafast_visitor_id: str | None = Field(default=None, max_length=64)


def _has(value: str, needles: tuple[str, ...]) -> bool:
    return any(n in value for n in needles)


def channel(touch: dict | None) -> str:
    if not touch:
        return "unknown"
    referrer = (touch.get("referrer") or "").lower()
    source = (touch.get("utm_source") or "").lower()
    seen = f"{referrer} {source}"
    if (touch.get("utm_medium") or "").lower() == "demo_video":
        return "demo_video"
    if _has(seen, _AI):
        return "ai_assistant"
    if touch.get("ref"):
        return "referral"
    if "youtube" not in seen and _has(seen, _SEARCH):
        return "search"
    if any(referrer == h or referrer.endswith("." + h) for h in _X_HOSTS) or source in _X_SOURCES:
        return "x"
    if _has(seen, _LINKEDIN):
        return "linkedin"
    if referrer or source:
        return "other_site"
    return "direct"


def record(org: Organization, touch: FirstTouch | None) -> None:
    """Store a new workspace's first touch and its channel."""
    data = {k: v.strip() for k, v in (touch.model_dump() if touch else {}).items() if v and v.strip()}
    org.first_touch = data or None
    marks = {k: v for k, v in data.items() if k != "datafast_visitor_id"}
    org.signup_channel = channel(marks) if touch is not None else "unknown"


_PHONE = re.compile(r"iPhone|iPod|Android.+Mobile|Windows Phone|Mobile.+Firefox", re.I)


def record_device(org: Organization, user_agent: str | None) -> None:
    """Note on a new workspace that it signed up from a phone, read from the
    signup request's own browser (the server's word, unlike the rest of the
    touch). Kept beside the first touch as "device"; a computer or a tablet
    leaves nothing."""
    if user_agent and _PHONE.search(user_agent):
        org.first_touch = {**(org.first_touch or {}), "device": "phone"}


def detail(touch: dict | None) -> str | None:
    """The most specific label of a touch, for the admin tables."""
    touch = touch or {}
    return touch.get("utm_campaign") or touch.get("ref") or touch.get("utm_source") or touch.get("referrer")
