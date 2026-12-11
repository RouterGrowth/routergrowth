"""Deterministic routing engine (brief §8). No LLM in the execution path."""

from collections.abc import Callable
from dataclasses import dataclass

from .adapters import is_live
from .catalog import CAPABILITIES, PROVIDERS, effective_status
from .config import get_settings
from .errors import ApiError, err

STRATEGIES = {"cheapest", "fastest", "highest_success_rate", "best_value", "specific_provider"}

WATERFALL_ATTEMPTS = 3

LOOKUP_UNITS = {"per_match", "per_verdict"}


def full_waterfall(capability: str) -> bool:
    billing = (CAPABILITIES.get(capability) or {}).get("billing") or {}
    return not billing.get("bill_on_no_match") and billing.get("unit") in LOOKUP_UNITS


def attempts(capability: str) -> int | None:
    """How many providers a run of this capability may try; None is all of them."""
    return None if full_waterfall(capability) else WATERFALL_ATTEMPTS


@dataclass
class RouteChoice:
    provider: str
    price_micro: int
    reason: str
    platform_funded: bool


InputQuote = Callable[[str], int | None]

InputCovers = Callable[[str], bool]

HealthOf = Callable[[str], str]

DEMOTED = {"degraded": 1, "outage": 2}


def _input_price(quote: InputQuote | None, provider: str, catalog_micro: int) -> tuple[int, str]:
    """(price, basis): the input's own quote when the adapter can price it
    before the run, the catalog price for one result otherwise."""
    q = quote(provider) if quote else None
    return (catalog_micro, "for one result") if q is None else (q, "for this input")


def mock_fallback(capability: str) -> bool:
    """True when MOCK_FALLBACK is on and no keyed or keyless provider serves this capability:
    it then answers from the mock adapter, marked simulated, instead of refusing the run."""
    settings = get_settings()
    if not (settings.enable_live_providers and settings.mock_fallback):
        return False
    cap = CAPABILITIES.get(capability) or {}
    return not any(is_live(o["provider"], capability) for o in cap.get("offers", [])
                   if PROVIDERS[o["provider"]].get("status") != "planned"
                   and PROVIDERS[o["provider"]].get("mode") != "customer_byok")


def _candidates(capability: str, max_cost_micro: int | None, quote: InputQuote | None = None,
                covers: InputCovers | None = None) -> list[dict]:
    cap = CAPABILITIES.get(capability)
    if cap is None:
        raise err("capability_not_found", f"Unknown capability '{capability}'. See /v1/catalog/capabilities.")
    live_mode = get_settings().enable_live_providers and not mock_fallback(capability)
    executable = effective_status(capability) == "live" if live_mode else cap["status"] == "live"
    if not executable:
        raise err("provider_not_available", f"Capability '{capability}' is coming_soon and cannot be executed yet.")
    out = []
    for offer in cap["offers"]:
        provider = PROVIDERS[offer["provider"]]
        if provider.get("status") == "planned":
            continue
        if provider.get("mode") == "customer_byok":
            continue
        if live_mode and not is_live(offer["provider"], capability):
            continue
        if covers is not None and not covers(offer["provider"]):
            continue
        price = offer["price_micro"]
        if max_cost_micro is not None and price > max_cost_micro:
            price, _ = _input_price(quote, offer["provider"], price)
            if price > max_cost_micro:
                continue
        out.append({**offer, "effective_price_micro": price, "platform_funded": True})
    return out


def _in_caller_terms(list_micro: int, markup_bps: int | None) -> int:
    """A list amount restated at the caller's own rate, rounded up so that a
    retry with max_cost at it clears the same check."""
    from . import pricing
    if markup_bps is None or markup_bps == pricing.MARKUP_BPS:
        return list_micro
    return -(-list_micro * max(markup_bps, pricing.MIN_MARKUP_BPS) // pricing.MARKUP_BPS)


def _over_cap(message: str, quoted_list: int, max_cost_micro: int, markup_bps: int | None,
              stated_max_cost_micro: int | None) -> ApiError:
    from . import billing
    quoted = billing.from_micro(_in_caller_terms(quoted_list, markup_bps))
    cap = billing.from_micro(stated_max_cost_micro if stated_max_cost_micro is not None else max_cost_micro)
    return err("cost_limit_exceeded", message.format(quoted=quoted, cap=cap), {"quoted": quoted, "max_cost": cap})


def _score(offer: dict, candidates: list[dict]) -> float:
    m = offer["metrics"]
    prices = [c["effective_price_micro"] for c in candidates]
    latencies = [c["metrics"]["latency_ms_p50"] for c in candidates]
    max_p, max_l = max(prices) or 1, max(latencies) or 1
    price_score = 1 - (offer["effective_price_micro"] / max_p)
    latency_score = 1 - (m["latency_ms_p50"] / max_l)
    success_score = m["success_rate"] if m["sample_size"] > 0 else 0.5
    freshness_score = 0.5
    return 0.45 * success_score + 0.25 * price_score + 0.20 * latency_score + 0.10 * freshness_score


def rank(capability: str, strategy: str, max_cost_micro: int | None,
         quote: InputQuote | None = None, health: HealthOf | None = None,
         prefer: str | None = None, covers: InputCovers | None = None,
         markup_bps: int | None = None, stated_max_cost_micro: int | None = None) -> list[RouteChoice]:
    """All eligible providers in waterfall order, sorted by the requested strategy.
    quote, when given, prices this exact input for offers the catalog price
    would exclude under max_cost. covers, when given, drops providers that do
    not serve this input. health, when given, moves degraded and down
    providers to the back of the waterfall, whatever the strategy. prefer then
    moves one provider to the front and keeps the rest of the waterfall behind
    it (pinning a provider stops there); an explicit request wins over health,
    as a pinned provider does. max_cost_micro is in list terms; markup_bps and
    stated_max_cost_micro, when given, are the caller's rate and its own cap,
    so a refusal states both amounts as the caller sees them."""
    if strategy not in STRATEGIES:
        raise err("invalid_request", f"Unknown routing strategy '{strategy}'.")
    cands = _candidates(capability, max_cost_micro, quote, covers)
    if not cands:
        if max_cost_micro is not None:
            priced = _candidates(capability, None, covers=covers)
            if priced:
                floor, basis = min(_input_price(quote, c["provider"], c["effective_price_micro"]) for c in priced)
                raise _over_cap(f"Every provider for '{capability}' quotes at least ${{quoted}} {basis}, "
                                "above max_cost ${cap}. Raise max_cost to at least the quote; inspect "
                                "shows each provider's price and the per-platform table.",
                                floor, max_cost_micro, markup_bps, stated_max_cost_micro)
        raise err("provider_not_available",
                  f"No provider currently satisfies '{capability}' within the requested constraints.")

    rest = list(cands)
    if strategy == "cheapest":
        rest.sort(key=lambda o: o["effective_price_micro"])
        reason = "lowest quoted price"
    elif strategy == "fastest":
        rest.sort(key=lambda o: o["metrics"]["latency_ms_p50"])
        reason = "lowest expected latency"
    elif strategy == "highest_success_rate":
        rest.sort(key=lambda o: (o["metrics"]["sample_size"] > 0, o["metrics"]["success_rate"]),
                  reverse=True)
        reason = ("highest measured success rate" if rest and rest[0]["metrics"]["sample_size"]
                  else "no measured data yet; defaulted to first eligible provider")
    elif not any(o["metrics"]["sample_size"] > 0 for o in rest):
        rest.sort(key=lambda o: o["effective_price_micro"])
        reason = "catalog order, no measured results yet"
    else:
        pool = list(rest)
        rest.sort(key=lambda o: _score(o, pool), reverse=True)
        reason = "highest weighted score within max cost (success 45%, price 25%, latency 20%, freshness 10%)"

    if health is not None and len(rest) > 1:
        verdicts = {o["provider"]: health(o["provider"]) for o in rest}
        demoted = [p for p, v in verdicts.items() if v in DEMOTED]
        if demoted:
            rest.sort(key=lambda o: DEMOTED.get(verdicts[o["provider"]], 0))
            reason += "; moved to the back: " + ", ".join(
                f"{p} ({verdicts[p]})" for p in sorted(demoted, key=lambda p: DEMOTED[verdicts[p]]))
    if prefer:
        first = [c for c in rest if c["provider"] == prefer]
        if first:
            rest = first + [c for c in rest if c["provider"] != prefer]
            reason = f"{prefer} first as requested, then {reason}"
        else:
            reason = f"{prefer} was requested first but is not available within max cost; {reason}"

    return [RouteChoice(c["provider"], c["effective_price_micro"], reason, c["platform_funded"])
            for c in rest]


def waterfall_cost_micro(capability: str, quote: InputQuote | None = None) -> int | None:
    """The list price that lets every provider a default run tries take its
    turn: the dearest of them, at this input's own quote when it has one.
    None when nothing can route the capability."""
    try:
        order = rank(capability, "best_value", None)[:attempts(capability)]
    except ApiError:
        return None
    if not order:
        return None
    return max(_input_price(quote, c.provider, c.price_micro)[0] for c in order)


def choose(capability: str, provider: str, strategy: str, max_cost_micro: int | None,
           quote: InputQuote | None = None, health: HealthOf | None = None,
           covers: InputCovers | None = None, prefer: str | None = None,
           markup_bps: int | None = None, stated_max_cost_micro: int | None = None) -> RouteChoice:
    """The one provider a run without fallback tries: the pinned one, else the
    head of the waterfall, routing.prefer first (it was dropped here until
    2026-11-09, so prefer with allow_fallback false ran the cheapest provider)."""
    if provider != "auto":
        cands = _candidates(capability, None)
        match = next((c for c in cands if c["provider"] == provider), None)
        if match is None:
            raise err("provider_not_available",
                      f"Provider '{provider}' is not available for '{capability}' on your account.")
        price = match["effective_price_micro"]
        if max_cost_micro is not None and price > max_cost_micro:
            price, basis = _input_price(quote, provider, price)
            if price > max_cost_micro:
                raise _over_cap(f"Provider '{provider}' quotes at least ${{quoted}} {basis}, above max_cost ${{cap}}.",
                                price, max_cost_micro, markup_bps, stated_max_cost_micro)
        return RouteChoice(provider, price, "provider pinned by request", match["platform_funded"])
    return rank(capability, strategy, max_cost_micro, quote, health, prefer=prefer, covers=covers,
                markup_bps=markup_bps, stated_max_cost_micro=stated_max_cost_micro)[0]
