"""Onboarding questions asked once on the dashboard welcome screen: the
person's role, team size, what they want to build and how they heard about
RouterGrowth, plus their company website when they signed up with a personal
mailbox (the email domain already says it otherwise). Stored on the user;
read in /admin. The dashboard renders these lists in this order."""

from . import abuse
from .config import get_settings

ROLES = [
    ("founder", "Founder"),
    ("sales", "Sales"),
    ("marketing", "Marketing"),
    ("growth", "Growth / RevOps"),
    ("engineering", "Software development"),
    ("product", "Product"),
    ("agency", "Agency / freelance"),
    ("other", "Other"),
]

SOURCES = [
    ("x", "X (Twitter)"),
    ("linkedin", "LinkedIn"),
    ("search", "Google search"),
    ("ai_assistant", "ChatGPT, Claude or another AI"),
    ("friend", "Friend or colleague"),
    ("community", "Reddit, HN or a community"),
    ("directory", "MCP or skills directory"),
    ("other", "Other"),
]

TEAM_SIZES = [
    ("solo", "Solo"),
    ("2-20", "2-20"),
    ("21-200", "21-200"),
    ("200+", "200+"),
]

USE_CASES = [
    ("leads", "Lead lists and enrichment"),
    ("outbound", "Cold outbound"),
    ("seo", "SEO and AI visibility"),
    ("social", "Social and competitor research"),
    ("ads", "Ad research and creatives"),
    ("product", "An agent or product on the API"),
    ("exploring", "Still exploring"),
]

QUESTIONS = {"role": {k for k, _ in ROLES}, "team_size": {k for k, _ in TEAM_SIZES},
             "use_case": {k for k, _ in USE_CASES}, "heard_from": {k for k, _ in SOURCES}}
MULTI = {"use_case"}


def answer(field: str, value) -> str | None:
    """A given answer as stored, or None when it is not one of the field's keys.
    A multi-answer field takes a list (or one key) and keeps its keys in order."""
    keys = QUESTIONS[field]
    if field not in MULTI:
        return value if isinstance(value, str) and value in keys else None
    picks = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    picks = list(dict.fromkeys(picks))
    if not picks or any(not isinstance(p, str) or p not in keys for p in picks):
        return None
    return ",".join(picks)


def use_cases(value: str | None) -> list[str]:
    """The stored use_case as its keys, first picked first."""
    return [k for k in (value or "").split(",") if k]


def primary_use_case(value: str | None) -> str | None:
    """The first use case picked: the one the first job and the emails follow."""
    picks = use_cases(value)
    return picks[0] if picks else None


def asks_company_website(user) -> bool:
    """A personal mailbox says nothing about the company behind it, so the
    dashboard asks for the site. Skippable: nobody is turned away."""
    return user is not None and abuse.email_domain(user.email) in abuse.FREE_MAIL


def app_domains() -> list[str]:
    """settings.app_onboarding_domains as a list: bare lowercase domains, or "*"."""
    return [d.strip().lower().lstrip("@") for d in get_settings().app_onboarding_domains.split(",") if d.strip()]


def in_app(user) -> bool:
    """Whether this person's onboarding happens in the app: it asks the questions there, so nothing
    else asks them."""
    domains = app_domains()
    return user is not None and ("*" in domains or abuse.email_domain(user.email) in domains)


def profile(user) -> dict | None:
    """The answers as whoami returns them; None until the user has answered."""
    if user is None or user.profile_answered_at is None:
        return None
    return {**{field: getattr(user, field) for field in QUESTIONS}, "company_website": user.company_website}
