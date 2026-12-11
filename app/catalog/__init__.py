"""Catalog: the seed tables plus the accuracy layer."""

from .seed import CAPABILITIES, CATEGORIES, PROVIDERS, get_capability, get_provider, live_capabilities

__all__ = ["CAPABILITIES", "CATEGORIES", "PROVIDERS", "get_capability", "get_provider",
           "live_capabilities", "effective_status", "provider_status", "wired_providers",
           "coverage", "account_active", "is_listed", "listed_capabilities", "starting_price_micro"]


def is_listed(slug: str) -> bool:
    """Unlisted capabilities ("listed": False in the seed) stay runnable and
    inspectable by name but appear on no public surface: catalog listing,
    discover, site pages, llms.txt, sitemap, the frozen export."""
    return bool((CAPABILITIES.get(slug) or {}).get("listed", True))


def listed_capabilities() -> dict[str, dict]:
    return {slug: cap for slug, cap in CAPABILITIES.items() if cap.get("listed", True)}


def account_active(provider: str) -> bool:
    """The platform holds a funded, wired account with this provider."""
    return (PROVIDERS.get(provider) or {}).get("account") == "active"


def wired_providers(slug: str) -> list[str]:
    """Providers with a real adapter AND an active platform account for this
    capability, in offer order. An adapter without an account is "ready", not live."""
    from ..adapters import wired_capabilities
    cap = CAPABILITIES.get(slug) or {}
    return [o["provider"] for o in cap.get("offers", [])
            if slug in wired_capabilities(o["provider"]) and account_active(o["provider"])]


def starting_price_micro(slug: str) -> int | None:
    """The "from" price: the cheapest offer that can run today."""
    offers = (CAPABILITIES.get(slug) or {}).get("offers", [])
    live = set(wired_providers(slug))
    prices = [o["price_micro"] for o in offers if o["provider"] in live] or [o["price_micro"] for o in offers]
    return min(prices) if prices else None


def effective_status(slug: str) -> str:
    """live: a real adapter serves it. coming_soon: listed, sandbox-only or unwired."""
    return "live" if wired_providers(slug) else "coming_soon"


def provider_status(provider: str) -> str:
    """live (adapter + account) | ready (adapter built, account pending) |
    sandbox (mock only, adapter next) | planned.

    Bring-your-own-key is not offered for now: a byok-only provider reads as
    planned on every surface and never routes."""
    from ..adapters import wired_capabilities
    p = PROVIDERS.get(provider) or {}
    if wired_capabilities(provider):
        return "live" if account_active(provider) else "ready"
    if p.get("mode") == "customer_byok":
        return "planned"
    return p.get("status", "planned")


def coverage(slug: str) -> dict[str, list[str]]:
    """provider → platforms (or engines / assistants) served by its real adapter."""
    from ..adapters import wired_platforms
    return {p: wired_platforms(p, slug) for p in wired_providers(slug)}
