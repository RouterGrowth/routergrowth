"""Adapter registry."""

from importlib import import_module

from ..catalog import CAPABILITIES
from ..config import get_settings
from .base import ProviderAdapter
from .mock import MockAdapter

LIVE_ADAPTERS: dict[str, tuple[str, str, object]] = {
    "hnsearch": ("hnsearch", "HackerNewsAdapter", lambda s: True),
    "apify": ("apify", "ApifyAdapter", lambda s: bool(s.apify_api_token)),
    "dataforseo": ("dataforseo", "DataForSEOAdapter", lambda s: bool(s.dataforseo_login and s.dataforseo_password)),
    "leadmagic": ("leadmagic", "LeadMagicAdapter", lambda s: bool(s.leadmagic_api_key)),
    "tomba": ("tomba", "TombaAdapter", lambda s: bool(s.tomba_api_key and s.tomba_api_secret)),
    "icypeas": ("icypeas", "IcypeasAdapter", lambda s: bool(s.icypeas_api_key)),
    "hunter": ("hunter", "HunterAdapter", lambda s: bool(s.hunter_api_key)),
    "findymail": ("findymail", "FindymailAdapter", lambda s: bool(s.findymail_api_key)),
    "millionverifier": ("millionverifier", "MillionVerifierAdapter", lambda s: bool(s.millionverifier_api_key)),
    "exa": ("exa", "ExaAdapter", lambda s: bool(s.exa_api_key)),
    "firecrawl": ("firecrawl", "FirecrawlAdapter", lambda s: bool(s.firecrawl_api_key)),
    "tinyfish": ("tinyfish", "TinyFishAdapter", lambda s: bool(s.tinyfish_api_key)),
    "fal": ("fal", "FalAdapter", lambda s: bool(s.fal_key)),
    "fireround": ("fireround", "FireroundAdapter", lambda s: bool(s.firecrawl_api_key and s.apify_api_token)),
    "aviato": ("aviato", "AviatoAdapter", lambda s: bool(s.firecrawl_api_key)),
    "upspring": ("upspring", "UpspringAdapter", lambda s: bool(s.firecrawl_api_key)),
    "predictleads": ("predictleads", "PredictLeadsAdapter", lambda s: bool(s.predictleads_api_key and s.predictleads_api_token)),
    "scrapecreators": ("scrapecreators", "ScrapeCreatorsAdapter", lambda s: bool(s.scrapecreators_api_key)),
    "routergrowth": ("routergrowth", "RouterGrowthAdapter", lambda s: True),
    "tikhub": ("tikhub", "TikHubAdapter", lambda s: bool(s.tikhub_api_key)),
    "agentmail": ("agentmail", "AgentMailAdapter", lambda s: bool(s.agentmail_api_key)),
    "mailivery": ("mailivery", "MailiveryAdapter", lambda s: bool(s.mailivery_api_key and s.agentmail_api_key)),
    "namecom": ("namecom", "NameComAdapter", lambda s: bool(s.namecom_username and s.namecom_token)),
    "unipile": ("unipile", "UnipileAdapter", lambda s: bool(s.unipile_dsn and s.unipile_api_key)),
    "hubspot": ("hubspot", "HubSpotAdapter", lambda s: bool(s.composio_api_key)),
    "searchconsole": ("searchconsole", "SearchConsoleAdapter", lambda s: bool(s.composio_api_key)),
    "googleads": ("googleads", "GoogleAdsAdapter", lambda s: bool(s.composio_api_key)),
    "googleanalytics": ("googleanalytics", "GoogleAnalyticsAdapter", lambda s: bool(s.composio_api_key)),
    "salesforce": ("salesforce", "SalesforceAdapter", lambda s: bool(s.composio_api_key)),
    "slack": ("slack", "SlackAdapter", lambda s: bool(s.composio_api_key)),
    "teams": ("teams", "TeamsAdapter", lambda s: bool(s.composio_api_key)),
    "jira": ("jira", "JiraAdapter", lambda s: bool(s.composio_api_key)),
    "linkedinads": ("linkedinads", "LinkedInAdsAdapter", lambda s: bool(s.composio_api_key)),
    "googlemail": ("googlemail", "GoogleMailAdapter", lambda s: bool(s.composio_api_key)),
    "outlook": ("outlook", "OutlookAdapter", lambda s: bool(s.composio_api_key)),
    "inboxkit": ("inboxkit", "InboxKitAdapter", lambda s: len(s.provider_keys_secret.strip()) >= 32),
    "postiz": ("postiz", "PostizAdapter", lambda s: len(s.provider_keys_secret.strip()) >= 32),
    "oriane": ("oriane", "OrianeAdapter", lambda s: len(s.provider_keys_secret.strip()) >= 32),
    "supermemory": ("supermemory", "SupermemoryAdapter", lambda s: bool(s.supermemory_api_key)),
    "usaspending": ("usaspending", "USAspendingAdapter", lambda s: True),
    "grantsgov": ("grantsgov", "GrantsGovAdapter", lambda s: True),
    "federalregister": ("federalregister", "FederalRegisterAdapter", lambda s: True),
    "rechercheentreprises": ("frgov", "RechercheEntreprisesAdapter", lambda s: True),
    "bodacc": ("frgov", "BODACCAdapter", lambda s: True),
    "decp": ("frgov", "DECPAdapter", lambda s: True),
    "boamp": ("frgov", "BOAMPAdapter", lambda s: True),
    "francetravail": ("francetravail", "FranceTravailAdapter",
                      lambda s: bool(s.france_travail_client_id and s.france_travail_client_secret)),
    "apollo": ("apollo", "ApolloAdapter", lambda s: bool(s.apollo_api_key)),
    "usajobs": ("usajobs", "USAJOBSAdapter", lambda s: bool(s.usajobs_api_key and s.usajobs_user_agent)),
    "rb2b": ("rb2b", "RB2BAdapter", lambda s: bool(s.rb2b_api_key)),
    "bloomberry": ("bloomberry", "BloomberryAdapter", lambda s: bool(s.bloomberry_api_key)),
    "fundable": ("fundable", "FundableAdapter", lambda s: bool(s.fundable_api_key)),
    "gemini": ("geminidecision", "GeminiDecisionAdapter", lambda s: bool(s.gemini_api_key)),
}


def _module(provider_slug: str):
    entry = LIVE_ADAPTERS.get(provider_slug)
    return import_module(f".{entry[0]}", __name__) if entry else None


def _aliases(mod) -> set[str]:
    return {"*"} | set(getattr(mod, "ALIASES", set()))


def wired_capabilities(provider_slug: str) -> set[str]:
    """Capabilities this provider serves with a real adapter, credentials aside."""
    mod = _module(provider_slug)
    if mod is None:
        return set()
    table = getattr(mod, "ACTORS", None)
    if table is None:
        table = getattr(mod, "ENDPOINTS", {})
    return set(table)


def wired_platforms(provider_slug: str, capability: str) -> list[str]:
    """Platforms / engines / assistants the real adapter serves for a capability.
    Empty list means the capability has no platform axis."""
    mod = _module(provider_slug)
    if mod is None:
        return []
    actors = getattr(mod, "ACTORS", None)
    if actors is not None:
        hidden = _aliases(mod)
        return [k for k in actors.get(capability, {}) if k not in hidden]
    return list(getattr(mod, "PLATFORMS", {}).get(capability, []))


def verified_platforms(provider_slug: str, capability: str) -> list[str]:
    """Platforms proven with a real smoke run (subset of wired_platforms)."""
    mod = _module(provider_slug)
    if mod is None or capability not in wired_capabilities(provider_slug):
        return []
    verified = getattr(mod, "VERIFIED", set())
    if getattr(mod, "ACTORS", None) is not None:
        wired = wired_platforms(provider_slug, capability)
        if not wired:
            return ["*"] if (capability, "*") in verified else []
        return [p for p in wired if (capability, p) in verified]
    if capability not in verified:
        return []
    return wired_platforms(provider_slug, capability) or ["*"]


def is_verified(provider_slug: str, capability: str) -> bool:
    return bool(verified_platforms(provider_slug, capability))


def wired_pricing(provider_slug: str, capability: str) -> dict | None:
    """The adapter's runtime price table for a capability, in micro-USD."""
    mod = _module(provider_slug)
    if mod is None:
        return None
    table = getattr(mod, "PRICING", {}).get(capability)
    if not table:
        return None
    if getattr(mod, "ACTORS", None) is not None:
        hidden = _aliases(mod) - {"*"}
        return {"by_platform": {k: v for k, v in table.items() if k not in hidden}}
    if "by_platform" in table:
        return {"by_platform": table["by_platform"]}
    return {**table, "default_limit": getattr(mod, "LIMITS", {}).get(capability)}


def _credentialed(provider_slug: str) -> bool:
    entry = LIVE_ADAPTERS.get(provider_slug)
    return bool(entry and entry[2](get_settings()))


def live_capabilities(provider_slug: str) -> set[str]:
    """Capabilities this provider serves with a real adapter under the current
    credentials. Empty outside live mode — and for every mock-served provider."""
    if not get_settings().enable_live_providers:
        return set()
    return wired_capabilities(provider_slug) if _credentialed(provider_slug) else set()


def is_live(provider_slug: str, capability: str) -> bool:
    return capability in live_capabilities(provider_slug)


def get_adapter(provider_slug: str, capability: str) -> ProviderAdapter:
    cap = CAPABILITIES[capability]
    offer = next(o for o in cap["offers"] if o["provider"] == provider_slug)
    if is_live(provider_slug, capability):
        mod = _module(provider_slug)
        return getattr(mod, LIVE_ADAPTERS[provider_slug][1])(offer["price_micro"])
    return MockAdapter(provider_slug, offer["price_micro"])
