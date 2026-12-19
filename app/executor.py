"""Run executor: state machine + required billing flow (brief §9), with
waterfall failover across providers — the point of a router.

created → reserved → running → succeeded | no_match | failed | timed_out"""

import difflib
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.orm import Session

from . import (billing, entitlements, features, guards, pacing, pricing, provider_budget, referrals, sendguard, stripe_gateway, tables,
               verification)
from . import access, attachments, clients, entities, keyvault, metrics, optouts, pay_links, search_filters
from . import composio_actions, endpoints as endpoints_mod
from .adapters import get_adapter, icypeas
from .adapters.base import Outcome
from .adapters.endpoint import EndpointAdapter
from .catalog import CAPABILITIES, PROVIDERS
from .config import get_settings
from .errors import ApiError, err
from .models import ApiRun, OrganizationResource, ProviderAttempt
from .routing import WATERFALL_ATTEMPTS, InputCovers, InputQuote, attempts, choose, full_waterfall, rank, waterfall_cost_micro
from .watch import FAILED_OUTCOMES

log = logging.getLogger("routergrowth.executor")

MAX_WATERFALL_ATTEMPTS = WATERFALL_ATTEMPTS

INPUT_PRICED_CAPS = {"people.search"}

REPEAT_CAPS = {"people.search", "company.search", "company.enrich", "company.funding",
               "person.enrich", "contact.find", "contact.phone", "contact.decision_maker"}
REPEAT_HOURS = 12
REPEAT_PREFIX = "repeat of "

TERMINAL_BY_OUTCOME = {
    "succeeded": "succeeded",
    "no_match": "no_match",
    "provider_error": "failed",
    "provider_rate_limited": "failed",
    "provider_timeout": "timed_out",
}


class ResourceStore:
    """Per-organization, per-provider registry handed to adapters as context["resources"].

    In a team, a member reaches a mailbox or a connected account only when it
    is allocated to them (app/access.py): reading one that is not refuses with
    who to ask, and listings leave it out. The acting person is the one noted
    on the database session."""

    def __init__(self, db: Session, organization_id: str, provider: str):
        self.db, self.org, self.provider = db, organization_id, provider

    def get(self, kind: str, name: str) -> dict | None:
        row = self.db.query(OrganizationResource).filter_by(
            organization_id=self.org, provider=self.provider, kind=kind, name=name).first()
        if row is not None:
            access.require_account(self.db, row)
        return {"external_id": row.external_id, "meta": dict(row.meta or {}), "name": row.name} if row else None

    def find_by_external_id(self, kind: str, external_id: str) -> dict | None:
        row = self.db.query(OrganizationResource).filter_by(
            organization_id=self.org, provider=self.provider, kind=kind, external_id=external_id).first()
        if row is not None:
            access.require_account(self.db, row)
        return {"external_id": row.external_id, "meta": dict(row.meta or {}), "name": row.name,
                "created_at": row.created_at} if row else None

    def put(self, kind: str, name: str, external_id: str, meta: dict | None = None) -> None:
        row = self.db.query(OrganizationResource).filter_by(
            organization_id=self.org, provider=self.provider, kind=kind, name=name).first()
        if row is None:
            row = OrganizationResource(organization_id=self.org, provider=self.provider, kind=kind, name=name,
                                       external_id=external_id, meta=meta or {})
            self.db.add(row)
            self.db.flush()
            access.connected(self.db, row)
        else:
            access.require_account(self.db, row)
            row.external_id, row.meta = external_id, meta or row.meta
        self.db.commit()

    def remove(self, kind: str, name: str) -> bool:
        """Drop one row and whatever allocations point at it; False when there was none."""
        row = self.db.query(OrganizationResource).filter_by(
            organization_id=self.org, provider=self.provider, kind=kind, name=name).first()
        if row is None:
            return False
        access.require_account(self.db, row)
        access.forget(self.db, access.ACCOUNT, row.id)
        self.db.delete(row)
        self.db.commit()
        return True

    def keep_key(self, external_id: str, api_key: str) -> str:
        """Seal and store a connection's key; returns the hint a listing may show."""
        return keyvault.put(self.db, self.org, self.provider, external_id, api_key)

    def key(self, external_id: str):
        """The connection's key as a Secret, or None. keyvault.VaultError when it cannot be opened."""
        return keyvault.get(self.db, self.org, self.provider, external_id)

    def drop_key(self, external_id: str) -> bool:
        return keyvault.drop(self.db, self.org, self.provider, external_id)

    def withheld(self, kind: str) -> int:
        """How many of this kind the workspace has that the acting person may not use."""
        return access.withheld(self.db, self.org, self.provider, kind)

    def for_provider(self, provider: str) -> "ResourceStore":
        """The same organization's registry for another provider: how the
        warm-up adapter checks that an inbox belongs to the workspace."""
        return ResourceStore(self.db, self.org, provider)

    def _rows(self, kind: str, allowed: set | None) -> list[dict]:
        rows = self.db.query(OrganizationResource).filter_by(organization_id=self.org, provider=self.provider, kind=kind).all()
        return [{"external_id": r.external_id, "meta": dict(r.meta or {}), "name": r.name} for r in rows
                if allowed is None or r.id in allowed]

    def everything(self, kind: str) -> list[dict]:
        """Every row, whoever holds it: for checks about the workspace as a whole
        (is the domain still in use), never for showing or using what comes back."""
        return self._rows(kind, None)

    def list(self, kind: str) -> list[dict]:
        allowed = None if kind not in access.ACCOUNT_KINDS else access.account_ids(self.db, self.org)
        return self._rows(kind, allowed)

    def held_elsewhere(self, kind: str, external_id: str) -> bool:
        """Whether another organization holds this provider object: one that
        workspaces share (a Mailivery blacklist monitor, one per domain for the
        whole platform account) or one a workspace must never adopt (a mailbox
        another workspace connected). Says yes or no, never who."""
        if not external_id:
            return False
        return self.db.query(OrganizationResource.id).filter(
            OrganizationResource.provider == self.provider, OrganizationResource.kind == kind,
            OrganizationResource.external_id == str(external_id),
            OrganizationResource.organization_id != self.org).first() is not None

    def prune(self, kind: str, older_than: timedelta) -> int:
        """Drop this kind's rows not touched for older_than: short-lived entries
        such as people.search cursors, which pile up one per page read."""
        cutoff = datetime.now(timezone.utc) - older_than
        n = self.db.query(OrganizationResource).filter(
            OrganizationResource.organization_id == self.org, OrganizationResource.provider == self.provider,
            OrganizationResource.kind == kind, OrganizationResource.updated_at < cutoff).delete(synchronize_session=False)
        self.db.commit()
        return n

    def delete(self, kind: str, name: str) -> bool:
        row = self.db.query(OrganizationResource).filter_by(
            organization_id=self.org, provider=self.provider, kind=kind, name=name).first()
        if row is None:
            return False
        access.require_account(self.db, row)
        access.forget(self.db, access.ACCOUNT, row.id)
        self.db.delete(row)
        self.db.commit()
        return True


def input_quoter(db: Session, organization_id: str, capability: str, payload: dict) -> InputQuote:
    """provider -> the list price this exact input quotes on that provider's
    adapter: the quote the run holds and settles on, validated with the same
    tenancy context the waterfall gives it. None when the adapter cannot
    validate or price the input before the run; the catalog price then
    decides, as it did before. Lazy and memoized: an adapter is asked only
    when its catalog price would refuse the call (above max_cost, or above
    the balance at submit), and once per request."""
    cache: dict[str, int | None] = {}

    def quote(provider: str) -> int | None:
        if provider not in cache:
            try:
                adapter = get_adapter(provider, capability)
                adapter.context = {"organization_id": organization_id,
                                   "resources": ResourceStore(db, organization_id, provider)}
                validated = adapter.validate_input(capability, dict(payload))
                cache[provider] = int(adapter.quote(capability, validated).price_micro)
            except Exception:
                cache[provider] = None
        return cache[provider]

    return quote


def input_covers(db: Session, organization_id: str, capability: str, payload: dict) -> InputCovers | None:
    """provider -> False when its adapter refuses this input's platform as a
    coverage gap (provider_not_available). None when the input has no platform,
    so every other capability routes as before. Any other validation error is
    left for the run to report. Lazy and memoized, once per request."""
    if not (isinstance(payload, dict) and payload.get("platform")):
        return None
    cache: dict[str, bool] = {}

    def covers(provider: str) -> bool:
        if provider not in cache:
            try:
                adapter = get_adapter(provider, capability)
                adapter.context = {"organization_id": organization_id,
                                   "resources": ResourceStore(db, organization_id, provider)}
                adapter.validate_input(capability, dict(payload))
                cache[provider] = True
            except Exception as exc:
                cache[provider] = getattr(exc, "code", None) != "provider_not_available"
        return cache[provider]

    return covers


def _hold_micro(quoted: int, max_cost_micro: int | None) -> int:
    """Pre-call hold: the quote plus headroom for a cost-plus charge above it.
    Never below the quote, never above the caller's max_cost."""
    hold = quoted * get_settings().cost_plus_hold_factor_bps // 10_000
    if max_cost_micro is not None:
        hold = min(hold, max_cost_micro)
    return max(hold, quoted)


def _charge_micro(quoted: int, cost_micro: int | None, hold_micro: int,
                  max_cost_micro: int | None, markup_bps: int | None = None) -> int:
    """Cost-plus settlement: max(quote, cost x markup) when the settling
    attempt's provider cost is known, the quote alone otherwise. Capped by the
    hold (settle() enforces it too) and the caller's max_cost. The quote and
    the markup are the workspace's (a partner rate applies to both)."""
    charge = quoted
    if cost_micro:
        charge = max(charge, cost_micro * (markup_bps or get_settings().cost_plus_markup_bps) // 10_000)
    if max_cost_micro is not None:
        charge = min(charge, max_cost_micro)
    return min(charge, hold_micro)


def _provider_cost(adapter, capability: str, payload: dict, response) -> tuple[int | None, str | None]:
    """What the provider charged the platform for one attempt, for the internal
    ledger. Never raises: a cost we cannot read is recorded as unknown."""
    if response is None:
        return None, None
    fn = getattr(adapter, "cost", None)
    if fn is None:
        return None, None
    try:
        cost, source = fn(capability, payload, response)
        return (int(cost) if cost is not None else None), source
    except Exception:
        log.exception("cost read failed capability=%s", capability)
        return None, None


def _provider_ref(response) -> str | None:
    """The provider's own id for the call (an Apify run), kept on the attempt
    so its final bill can be read after settlement (app.apify_costs)."""
    payload = getattr(response, "payload", None)
    run = payload.get("run") if isinstance(payload, dict) else None
    ref = run.get("id") if isinstance(run, dict) else None
    return str(ref) if ref else None


def _max_cost_micro(routing_opts: dict) -> int | None:
    max_cost = routing_opts.get("max_cost")
    return billing.to_micro(max_cost) if max_cost is not None else None


def _order_by_quote(capability: str, payload: dict, candidates: list, prefer: str | None = None) -> list:
    """Cheapest quote for this exact input first; a provider that cannot take
    the input keeps its place at the back, where validation skips it. A
    routing.prefer provider stays first, as routing.rank put it and as the
    receipt says (2026-10-28: prefer=apollo ran the lead database first while
    the reason read "apollo first as requested")."""
    def key(item):
        index, choice_ = item
        if choice_.provider == prefer:
            return (-1, 0, index)
        try:
            adapter = get_adapter(choice_.provider, capability)
            return (0, int(adapter.quote(capability, adapter.validate_input(capability, dict(payload))).price_micro), index)
        except Exception:
            return (1, 0, index)
    return [c for _, c in sorted(enumerate(candidates), key=key)]


def _recent_miss(db: Session, run: ApiRun, candidates: list) -> ApiRun | None:
    """The workspace's own no_match on this exact input in the last hours, if
    every provider that would run now already answered it then. A hit since,
    a provider added since, a different routing, routing.fresh, or a watch
    refresh all run for real. A replay never counts as evidence itself, so the
    window starts at the last run that reached a provider and cannot extend."""
    asked = lambda o: {k: v for k, v in (o or {}).items() if k not in ("fresh", "skipped")}
    opts = asked(run.routing_opts)
    if run.capability not in REPEAT_CAPS or (run.routing_opts or {}).get("fresh"):
        return None
    since = datetime.now(timezone.utc) - timedelta(hours=REPEAT_HOURS)
    rows = (db.query(ApiRun)
            .filter(ApiRun.organization_id == run.organization_id, ApiRun.capability == run.capability,
                    ApiRun.environment == run.environment, ApiRun.status.in_(("succeeded", "no_match")),
                    ApiRun.finished_at >= since, ApiRun.id != run.id)
            .order_by(ApiRun.finished_at.desc()).limit(200).all())
    for prior in rows:
        if (prior.routing_reason or "").startswith(REPEAT_PREFIX) or prior.input != run.input:
            continue
        if asked(prior.routing_opts) != opts:
            continue
        if prior.status == "succeeded":
            return None
        tried = {a.provider for a in db.query(ProviderAttempt).filter(ProviderAttempt.run_id == prior.id)
                 if a.outcome == "no_match"}
        if tried and {c.provider for c in candidates} <= tried:
            return prior
        return None
    return None


def _recent_raw_miss(db: Session, run: ApiRun) -> ApiRun | None:
    """The workspace's own no_match on this exact raw call in the last hours
    (RB2B's "no record found"), unless it hit since or routing.fresh is set.
    max_cost is ignored: it caps the price, it does not change the answer.
    Like _recent_miss, a replay is never evidence itself."""
    if (run.routing_opts or {}).get("fresh"):
        return None
    since = datetime.now(timezone.utc) - timedelta(hours=REPEAT_HOURS)
    rows = (db.query(ApiRun)
            .filter(ApiRun.organization_id == run.organization_id, ApiRun.provider == run.provider,
                    ApiRun.endpoint == run.endpoint, ApiRun.environment == run.environment,
                    ApiRun.status.in_(("succeeded", "no_match")), ApiRun.finished_at >= since, ApiRun.id != run.id)
            .order_by(ApiRun.finished_at.desc()).limit(200).all())
    for prior in rows:
        if (prior.routing_reason or "").startswith(REPEAT_PREFIX) or prior.input != run.input:
            continue
        return prior if prior.status == "no_match" else None
    return None


def check_enums(capability: str, payload: dict) -> None:
    """Refuse a value outside an input_schema enum before routing. Providers
    take unknown values silently and simply apply no filter (posted_within
    "30d", seniority "head": accepted, ignored, billed; 2026-09-12). platform
    is left to the adapters, which accept aliases such as twitter."""
    schema = (CAPABILITIES.get(capability) or {}).get("input_schema") or {}
    for name, spec in (schema.get("properties") or {}).items():
        if name == "platform" or not isinstance(spec, dict):
            continue
        value = payload.get(name)
        if value in (None, "", []):
            continue
        items = spec.get("items") if isinstance(spec.get("items"), dict) else {}
        allowed = spec.get("enum") if not isinstance(value, list) else items.get("enum")
        if not allowed:
            continue
        options = {str(a).lower() for a in allowed}
        values = value if isinstance(value, list) else [value]
        bad = [v for v in values if str(v).lower() not in options]
        if bad:
            shown = ", ".join(str(a) for a in allowed)
            raise err("invalid_request",
                      f"{name} must be one of {shown}; got {', '.join(repr(v) for v in bad)}.",
                      {"field": name, "allowed": list(allowed), "rejected": bad})


STRICT_FIELDS = {"people.search", "company.search"}
_FIELD_SYNONYMS = [
    ("titles", "title", "job_title", "job_titles", "jobtitles", "position", "positions", "roles", "role"),
    ("locations", "location", "country", "countries", "city", "cities", "region", "regions", "geo", "geography"),
    ("companies", "company", "company_name", "company_names", "organization", "organizations", "employer", "employers"),
    ("company_domains", "company_domain", "domain", "domains", "website", "websites", "company_website"),
    ("industries", "industry", "sector", "sectors", "vertical", "verticals"),
    ("company_headcount", "headcount", "company_size", "company_sizes", "size", "employees", "employee_count"),
    ("query", "q", "keyword", "keywords", "search", "text"),
    ("seniority", "seniorities", "level", "levels"),
    ("limit", "max_results", "count", "page_size", "per_page", "num"),
    ("cursor", "next_cursor", "page_token", "token"),
]


def _nearest_field(name: str, fields: list[str]) -> str | None:
    key = name.strip().lower().replace("-", "_").replace(" ", "_")
    for group in _FIELD_SYNONYMS:
        if key in group:
            return next((f for f in group if f in fields), None)
    close = difflib.get_close_matches(key, fields, n=1, cutoff=0.75)
    return close[0] if close else None


def check_fields(capability: str, payload: dict) -> None:
    """Refuse, before routing and free, an input field the capability does not
    take on the searches in STRICT_FIELDS, naming the field it most likely meant."""
    if capability not in STRICT_FIELDS:
        return
    fields = list(((CAPABILITIES.get(capability) or {}).get("input_schema") or {}).get("properties") or {})
    unknown = [k for k in payload if k not in fields]
    if not unknown:
        return
    named = [f"{k} (did you mean {near}?)" if (near := _nearest_field(k, fields)) else k for k in unknown]
    raise err("invalid_request",
              f"{capability} does not take {', '.join(named)}. Its fields: {', '.join(fields)}.",
              {"rejected": unknown, "allowed": fields,
               "suggested": {k: near for k in unknown if (near := _nearest_field(k, fields))}})


def _early_quote(choice, capability: str, payload: dict) -> int:
    """The first candidate's quote for a queued run's submit receipt, so a
    minutes-long video does not show "quoted $0" until it finishes. Best
    effort: the executor recomputes it at run time, and any adapter that
    needs runtime context to validate simply leaves it at 0."""
    if not choice.platform_funded:
        return 0
    try:
        adapter = get_adapter(choice.provider, capability)
        return int(adapter.quote(capability, adapter.validate_input(capability, dict(payload))).price_micro)
    except Exception:
        return 0


PINNED_HINT_CAPS = {"contact.find"}


def _pinned_waterfall_note(capability: str, strategy: str, routing_opts: dict, max_cost_micro: int | None,
                           tried: list[str], markup_bps: int, payload: dict | None) -> str:
    """A pinned (or fallback-off) miss on a capability whose misses are free:
    name the providers provider=auto would also have run and the max_cost that
    lets all of them in (2026-10-20: an agent pinned icypeas at its exact price
    for 25 contact.find calls, got 3 emails, and never learned the waterfall
    would have tried apollo and leadmagic for free on each miss)."""
    if capability not in PINNED_HINT_CAPS or CAPABILITIES[capability]["billing"].get("bill_on_no_match"):
        return ""
    try:
        waterfall = rank(capability, "best_value" if strategy == "specific_provider" else strategy, None)
    except ApiError:
        return ""
    others = []
    for choice in waterfall[:attempts(capability)]:
        if choice.provider in tried:
            continue
        amount = choice.price_micro
        if payload is not None:
            try:
                adapter = get_adapter(choice.provider, capability)
                amount = adapter.quote(capability, adapter.validate_input(capability, dict(payload))).price_micro
            except Exception:
                continue
        others.append((choice.provider, amount))
    if not others:
        return ""
    pinned = routing_opts.get("provider", "auto")
    how = f"pinned to {pinned}" if pinned != "auto" else "run with allow_fallback=false"
    cap = f" (max_cost ${billing.from_micro(max_cost_micro)})" if max_cost_micro is not None else ""
    needed = pricing.at_workspace_markup(max(amount for _, amount in others), markup_bps)
    names = " and ".join(provider for provider, _ in others)
    return (f"This run was {how}{cap}, so no other provider was tried. With provider auto and max_cost "
            f"{billing.from_micro(needed)} or more, {names} also run for this input; a miss is free on each, "
            f"so only a found email is charged.")


def excluded_fallbacks_note(capability: str, strategy: str, routing_opts: dict, max_cost_micro: int | None,
                            tried: list[str], markup_bps: int = pricing.MARKUP_BPS, payload: dict | None = None) -> str:
    """When max_cost kept the waterfall from trying another provider after a
    provider failure, say so in the error: the agent then raises the cap once
    instead of re-running the same call by hand (2026-09-16: an agent redid
    four failed web searches on a pinned provider at three times the price)."""
    if routing_opts.get("provider", "auto") != "auto" or not routing_opts.get("allow_fallback", True):
        return _pinned_waterfall_note(capability, strategy, routing_opts, max_cost_micro, tried, markup_bps, payload)
    if max_cost_micro is None:
        return ""
    try:
        others = [c for c in rank(capability, strategy, None) if c.provider not in tried]
    except ApiError:
        return ""
    list_cap = pricing.to_list_micro(max_cost_micro, markup_bps)
    quoted = []
    for choice in others:
        amount = choice.price_micro
        if payload is not None:
            try:
                adapter = get_adapter(choice.provider, capability)
                validated = adapter.validate_input(capability, dict(payload))
                amount = adapter.quote(capability, validated).price_micro
            except Exception:
                continue
        if amount > list_cap:
            quoted.append((choice.provider, amount))
    excluded = quoted
    if not excluded:
        return ""
    cheapest = pricing.at_workspace_markup(min(amount for _, amount in excluded), markup_bps)
    names = ", ".join(provider for provider, _ in excluded)
    plural, were = ("s", "were") if len(excluded) > 1 else ("", "was")
    return (f"{len(excluded)} fallback provider{plural} ({names}) quoted above max_cost "
            f"${billing.from_micro(max_cost_micro)} and {were} not tried; if your budget permits, retry once with max_cost "
            f"{billing.from_micro(cheapest)} or more to fail over.")


def _refusal_with_cap_note(e: ApiError, skipped: list[dict], capability: str, strategy: str, routing_opts: dict,
                           max_cost_micro: int | None, markup_bps: int, payload: dict) -> ApiError:
    """A run every route refused before any provider ran, with the routes max_cost
    kept out named next to the refusal."""
    e = _refusal_with_skips(e, skipped)
    if e.code != "provider_not_available":
        return e
    note = excluded_fallbacks_note(capability, strategy, routing_opts, max_cost_micro, [], markup_bps, payload)
    return err(e.code, f"{e.message} {note}", e.details) if note else e


def plan(db: Session, organization_id: str, capability: str, routing_opts: dict,
         quote: InputQuote | None = None, covers: InputCovers | None = None) -> tuple[list, str, list[dict]]:
    """Waterfall candidates for a request: (candidates, strategy, skipped).
    Raises the routing errors (unknown capability, nothing routable, pinned
    provider unavailable) so a caller can surface them before queuing.
    quote (input_quoter) prices this input where the catalog price would
    exclude an offer under max_cost. covers (input_covers) drops providers
    that do not serve this input from automatic routing. skipped lists the
    providers left out because their monthly credits are spent, each as
    {provider, reason}, for the receipt."""
    provider_req = routing_opts.get("provider", "auto")
    strategy = routing_opts.get("strategy", "best_value")
    allow_fallback = routing_opts.get("allow_fallback", True)
    prefer = routing_opts.get("prefer")
    if prefer and prefer not in PROVIDERS:
        raise err("invalid_request", f"Unknown provider '{prefer}' in routing.prefer. See /v1/catalog/providers.")
    bps = pricing.workspace_markup_bps(db, organization_id)
    max_cost_micro = pricing.to_list_micro(_max_cost_micro(routing_opts), bps)
    terms = {"markup_bps": bps, "stated_max_cost_micro": _max_cost_micro(routing_opts)}

    health = lambda provider: metrics.routing_status(db, provider, capability)
    skipped: list[dict] = []
    if provider_req != "auto" or not allow_fallback:
        candidates = [choose(capability, provider_req, strategy, max_cost_micro, quote, health, covers, prefer=prefer,
                             **terms)]
    else:
        covered = {"covers": covers} if covers else {}
        ranked = rank(capability, strategy, max_cost_micro, quote, health, **({"prefer": prefer} if prefer else {}),
                      **covered, **terms)
        spent = [c.provider for c in ranked if c.platform_funded and provider_budget.exhausted(db, c.provider)]
        usable = [c for c in ranked if c.provider not in spent]
        if usable and spent:
            skipped = [{"provider": p, "reason": provider_budget.spent_note(p)} for p in spent]
            if prefer in spent:
                base = rank(capability, strategy, max_cost_micro, quote, health, **covered)[0].reason
                for c in usable:
                    c.reason = f"{prefer} was requested first but has used this month's platform credits; {base}"
        candidates = (usable or ranked)[:attempts(capability)]
    return candidates, strategy, skipped


def _refusal_with_skips(e: ApiError, skipped: list[dict]) -> ApiError:
    """The last provider's refusal of the input, led by the providers the router
    left out before it. Alone, the refusal pointed at the skipped provider as
    the way through (2026-11-16: person.enrich by email answered "an email is
    enriched on apollo" while Apollo's credits were spent)."""
    if not skipped or e.code != "provider_not_available":
        return e
    return err("provider_not_available",
               f"{' '.join(s['reason'] for s in skipped)} No other provider can take this input: {e.message} "
               f"Retry once the credits reset, or send an input the other providers take.",
               {**(e.details or {}), "skipped": skipped})


def full_waterfall_opts(capability: str, routing_opts: dict, quote: InputQuote | None, markup_bps: int) -> dict:
    """A lookup's routing as it runs (routing.full_waterfall): a pinned
    provider is tried first and the rest follow, fallback stays on, and a
    max_cost under the dearest provider's price is raised to it. The caller's
    own values stay on the run as provider_requested and max_cost_requested."""
    if not full_waterfall(capability):
        return routing_opts
    opts = dict(routing_opts)
    pinned = opts.get("provider", "auto")
    if pinned != "auto":
        opts["provider"], opts["provider_requested"] = "auto", pinned
        opts["prefer"] = opts.get("prefer") or pinned
    opts["allow_fallback"] = True
    cap = _max_cost_micro(opts)
    full = waterfall_cost_micro(capability, quote)
    if cap is not None and full is not None:
        full = pricing.at_workspace_markup(full, markup_bps)
        if cap < full:
            opts["max_cost"], opts["max_cost_requested"] = billing.from_micro(full), opts["max_cost"]
    return opts


def raw_row(db: Session, provider: str | None, endpoint: str):
    """The registry row for a raw run, or the error that explains why not."""
    if not provider or provider == "auto":
        raise err("invalid_request", "A raw endpoint run needs its provider: pass \"provider\" with \"endpoint\".")
    state = endpoints_mod.raw_status(provider)
    if state == "excluded":
        raise err("provider_not_available",
                  f"{provider} is not available as a raw endpoint: {endpoints_mod.RAW_EXCLUDED[provider]}")
    if state == "unknown":
        raise err("provider_not_available", f"Unknown provider '{provider}'. See /v1/catalog/providers.")
    row = endpoints_mod.get_endpoint(db, provider, endpoint)
    if row is None or row.status != "active":
        raise err("endpoint_not_found",
                  f"Unknown endpoint '{endpoint}' for {provider}. Search with /v1/discover or list "
                  f"/v1/catalog/providers/{provider}/endpoints.")
    if state != "live":
        raise err("provider_not_available",
                  f"{provider} is listed but its platform account is not open yet; this endpoint cannot run today.")
    return row


def _charge_raw(cost_micro: int | None, estimate_micro: int | None, hold_micro: int,
                max_cost_micro: int | None, markup_bps: int | None = None) -> int:
    """Raw settlement: measured provider cost x markup when the provider
    reports its cost, the rate-card cost estimate x markup otherwise, and the
    hold without its headroom as the last resort. Never above the hold or
    max_cost. The markup is the workspace's."""
    settings = get_settings()
    bps = markup_bps or settings.cost_plus_markup_bps
    if cost_micro is not None:
        charge = cost_micro * bps // 10_000
    elif estimate_micro:
        charge = pricing.cost_at_markup(estimate_micro, bps)
    else:
        charge = hold_micro * 10_000 // settings.cost_plus_hold_factor_bps
    if max_cost_micro is not None:
        charge = min(charge, max_cost_micro)
    return max(0, min(charge, hold_micro))


def create_run(db: Session, *, organization_id: str, api_key_id: str | None, environment: str,
               capability: str | None, payload: dict, routing_opts: dict, status: str = "created",
               provider: str | None = None, endpoint: str | None = None,
               credential: str | None = None, surface: str | None = None) -> ApiRun:
    """Plan the route and persist the run. status="queued" hands it to the
    worker; "created" means the caller executes it inline right away.
    A raw endpoint run (endpoint set) skips routing: one provider, one call.
    credential and surface record how the run came in (models.ApiRun)."""
    via = {"credential": credential, "surface": surface, "acting_user_id": access.actor(db)}
    try:
        verification.require_unlocked(db, organization_id)
    except ApiError as e:
        blocked = ApiRun(organization_id=organization_id, api_key_id=api_key_id, environment=environment, **via,
                         capability=capability, provider=provider if endpoint else None, endpoint=endpoint,
                         status="blocked", error_code=e.code, error_message=e.message,
                         input=attachments.redact(payload) or payload, quoted_micro=0, charged_micro=0,
                         finished_at=datetime.now(timezone.utc))
        db.add(blocked)
        db.commit()
        e.details = {**(e.details or {}), "run_id": blocked.id}
        raise
    if endpoint:
        via = {**via, "client": clients.norm((routing_opts or {}).get("client")) or None}
        return _create_raw_run(db, organization_id=organization_id, api_key_id=api_key_id, environment=environment,
                               provider=provider, endpoint=endpoint, payload=payload, routing_opts=routing_opts,
                               status=status, via=via)
    if not capability:
        raise err("invalid_request", "Pass a capability, or a provider and an endpoint.")
    payload = entities.clean(payload)
    check_fields(capability, payload)
    check_enums(capability, payload)
    search_filters.parse(capability, payload)
    entitlements.require(db, organization_id, capability)
    routing_opts = {k: v for k, v in (routing_opts or {}).items() if k != "tables"}
    if capability == "people.search" and payload.get("cursor") is not None:
        routing_opts = icypeas.continue_search(payload, routing_opts, ResourceStore(db, organization_id, "icypeas"))
    tables_on = features.enabled(db, organization_id, "tables")
    via = {**via, "client": clients.of_run(db, organization_id, capability, payload, routing_opts) or None}

    def blocked_before_routing(e: ApiError) -> ApiError:
        blocked = ApiRun(organization_id=organization_id, api_key_id=api_key_id, environment=environment, **via,
                         capability=capability, status="blocked", error_code=e.code, error_message=e.message,
                         input=attachments.redact(payload) or payload, routing_opts=routing_opts,
                         quoted_micro=0, charged_micro=0,
                         finished_at=datetime.now(timezone.utc))
        db.add(blocked)
        db.commit()
        e.details = {**(e.details or {}), "run_id": blocked.id}
        return e

    try:
        optouts.check_send(db, capability, payload, organization_id if tables_on else None)
    except ApiError as e:
        raise blocked_before_routing(e)
    if tables_on:
        routing_opts["tables"] = True
        linked = tables.validate_links(db, organization_id, capability, routing_opts)
        try:
            sendguard.check(db, organization_id, environment, capability, payload, routing_opts, linked)
        except ApiError as e:
            raise blocked_before_routing(e)
    elif routing_opts.get("record") is not None or routing_opts.get("into") is not None:
        raise err("forbidden", features.TABLES_OFF)
    quote = input_quoter(db, organization_id, capability, payload)
    bps = pricing.workspace_markup_bps(db, organization_id)
    routing_opts = full_waterfall_opts(capability, routing_opts, quote, bps)
    candidates, strategy, _ = plan(db, organization_id, capability, routing_opts, quote,
                                   input_covers(db, organization_id, capability, payload))
    if status == "queued":
        wallet = billing.get_or_create_wallet(db, organization_id)
        funded = [c for c in candidates if c.platform_funded]
        cheapest = pricing.at_workspace_markup(min((c.price_micro for c in funded), default=0), bps)
        if not billing.covers(wallet, cheapest):
            quoted = [quote(c.provider) for c in funded]
            cheapest = min(cheapest, pricing.at_workspace_markup(
                min((c.price_micro if q is None else q for c, q in zip(funded, quoted)), default=0), bps))
        if not billing.covers(wallet, cheapest):
            raise pay_links.refusal(db, organization_id,
                                    f"Available balance ${billing.from_micro(billing.available_micro(wallet))} is below the "
                                    f"${billing.from_micro(cheapest)} this run reserves.", cheapest)
    run = ApiRun(
        organization_id=organization_id, api_key_id=api_key_id, environment=environment, **via,
        capability=capability, provider=candidates[0].provider, routing_strategy=strategy,
        routing_reason=candidates[0].reason, input=payload, routing_opts=routing_opts,
        quoted_micro=pricing.at_workspace_markup(_early_quote(candidates[0], capability, payload), bps) if status == "queued" else 0,
        platform_funded=candidates[0].platform_funded, status=status,
    )
    if status == "queued":
        try:
            guards.check(db, organization_id, cheapest)
        except ApiError as e:
            run.status, run.error_code, run.error_message = "blocked", e.code, e.message
            db.add(run)
            db.commit()
            raise
    db.add(run)
    db.commit()
    return run


def _create_raw_run(db: Session, *, organization_id: str, api_key_id: str | None, environment: str,
                    provider: str | None, endpoint: str, payload: dict, routing_opts: dict, status: str,
                    via: dict) -> ApiRun:
    row = raw_row(db, provider, endpoint)
    bps = pricing.workspace_markup_bps(db, organization_id)
    max_cost_micro = _max_cost_micro(routing_opts)
    hold = pricing.at_workspace_markup(
        endpoints_mod.hold_micro(row, payload.get("body"), pricing.to_list_micro(max_cost_micro, bps)), bps)
    if max_cost_micro is not None and endpoints_mod.priced_by_input(row, payload.get("body")):
        priced = pricing.cost_at_markup(endpoints_mod.estimate_micro(row, payload.get("body")) or 0, bps)
        if priced > max_cost_micro:
            fixed = endpoints_mod.fixed_price(row)
            raise err("cost_limit_exceeded",
                      f"{row.provider} {endpoint} "
                      + ("costs a fixed price per call" if fixed else "bills by what the input asks for (rows, depth, search operators)")
                      + f": this call is estimated at ${billing.from_micro(priced)}, above max_cost "
                      f"${billing.from_micro(max_cost_micro)}. "
                      + ("Raise max_cost to at least the estimate." if fixed else "Lower limit or depth, or raise max_cost."),
                      {"provider": row.provider, "quoted": billing.from_micro(priced),
                       "max_cost": billing.from_micro(max_cost_micro)})
    run = ApiRun(
        organization_id=organization_id, api_key_id=api_key_id, environment=environment, **via,
        capability=None, endpoint=endpoint, provider=row.provider, routing_strategy="specific_provider",
        routing_reason=f"raw endpoint {row.provider} {endpoint}: no routing, settles on measured provider cost after the run",
        input=payload, routing_opts=routing_opts,
        quoted_micro=pricing.cost_at_markup(endpoints_mod.estimate_micro(row, payload.get("body")) or 0, bps),
        platform_funded=True, status=status,
    )
    if status == "queued":
        wallet = billing.get_or_create_wallet(db, organization_id)
        if not billing.covers(wallet, hold):
            raise pay_links.refusal(db, organization_id,
                                    f"Available balance ${billing.from_micro(billing.available_micro(wallet))} is below the "
                                    f"${billing.from_micro(hold)} this raw call holds.", hold, lower_max_cost=True)
        try:
            guards.check(db, organization_id, hold)
        except ApiError as e:
            run.status, run.error_code, run.error_message = "blocked", e.code, e.message
            run.finished_at = datetime.now(timezone.utc)
            db.add(run)
            db.commit()
            raise
    db.add(run)
    db.commit()
    return run


def execute_run(db: Session, *, organization_id: str, api_key_id: str | None, environment: str,
                capability: str | None, payload: dict, routing_opts: dict,
                provider: str | None = None, endpoint: str | None = None,
                credential: str | None = None, surface: str | None = None) -> ApiRun:
    """Create and execute inline (the synchronous path and the tests)."""
    run = create_run(db, organization_id=organization_id, api_key_id=api_key_id, environment=environment,
                     capability=capability, payload=payload, routing_opts=routing_opts, status="created",
                     provider=provider, endpoint=endpoint, credential=credential, surface=surface)
    return run_existing(db, run)


def _finish_failed(db: Session, run: ApiRun, status: str, e: ApiError) -> None:
    run.status, run.error_code, run.error_message = status, e.code, e.message
    run.finished_at = datetime.now(timezone.utc)
    db.commit()


def _run_endpoint(db: Session, run: ApiRun) -> ApiRun:
    """One provider, one call, the provider's own payload back. Hold first,
    settle at measured cost x markup, release on failure."""
    organization_id = run.organization_id
    routing_opts = run.routing_opts or {}
    bps = pricing.workspace_markup_bps(db, organization_id)
    max_cost_micro = _max_cost_micro(routing_opts)
    list_cap = pricing.to_list_micro(max_cost_micro, bps)
    try:
        row = raw_row(db, run.provider, run.endpoint)
        if provider_budget.exhausted(db, row.provider):
            raise err("provider_not_available", f"{row.provider} {provider_budget.SPENT}; "
                                                f"its raw endpoints are unavailable until the next cycle.")
    except ApiError as e:
        _finish_failed(db, run, "failed", e)
        raise
    prior = _recent_raw_miss(db, run)
    if prior is not None:
        at = prior.finished_at.isoformat(timespec="seconds")
        run.status, run.error_code = "no_match", "no_match"
        run.error_message = (f"No record matched the input. The same call missed at {at} ({prior.id}) and was not "
                             f"sent again; nothing was charged. Pass routing.fresh=true to force a new attempt.")
        run.routing_reason = f"{REPEAT_PREFIX}{prior.id}: {row.provider} {run.endpoint} answered no_match at {at}"
        run.charged_micro = run.provider_cost_micro = run.duration_ms = 0
        run.finished_at = datetime.now(timezone.utc)
        db.commit()
        return run
    payload = dict(run.input or {})
    if composio_actions.is_action(row):
        adapter = composio_actions.ActionAdapter(row, endpoints_mod.hold_micro(row, payload.get("body"), list_cap),
                                                 organization_id, ResourceStore(db, organization_id, row.provider))
    else:
        adapter = EndpointAdapter(row, endpoints_mod.hold_micro(row, payload.get("body"), list_cap))
    run.status = "running"
    db.commit()
    try:
        payload = adapter.validate_input(payload)
    except ApiError as e:
        _finish_failed(db, run, "failed", e)
        raise
    hold = pricing.at_workspace_markup(endpoints_mod.hold_micro(row, payload.get("body"), list_cap), bps)
    adapter.hold_micro = endpoints_mod.hold_micro(row, payload.get("body"), list_cap)
    estimate = endpoints_mod.estimate_micro(row, payload.get("body"))
    wallet = billing.get_or_create_wallet(db, organization_id)
    try:
        guards.check(db, organization_id, hold)
    except ApiError as e:
        _finish_failed(db, run, "blocked", e)
        raise
    try:
        reservation = billing.reserve(db, wallet.id, run.id, hold)
    except ApiError as e:
        _finish_failed(db, run, "failed", e)
        raise
    run.quoted_micro = pricing.cost_at_markup(estimate or 0, bps)
    run.status = "reserved"
    db.commit()
    run.status = "running"
    db.commit()

    try:
        response = adapter.execute(payload)
        outcome = adapter.classify(response)
    except ApiError as e:
        response, outcome = None, Outcome("provider_error", billable=False, detail=e.message)
    except Exception:
        log.exception("raw adapter crash run=%s %s %s", run.id, run.provider, run.endpoint)
        response, outcome = None, Outcome("provider_error", billable=False,
                                          detail="The provider call failed unexpectedly. You were not charged.")
    cost_micro, cost_source = None, None
    if response is not None:
        try:
            cost_micro, cost_source = adapter.cost(payload, response)
        except Exception:
            log.exception("raw cost read failed run=%s", run.id)
    settled = 0
    if outcome.billable:
        charged = _charge_raw(cost_micro, estimate, reservation.amount_micro, max_cost_micro, bps)
        if charged > 0:
            billing.settle(db, reservation.id, charged)
            settled = charged
            try:
                stripe_gateway.maybe_auto_topup(db, organization_id)
            except Exception:
                log.exception("auto top-up check failed org=%s", organization_id)
        else:
            billing.release(db, reservation.id)
    else:
        billing.release(db, reservation.id)
    duration = response.duration_ms if response else 0
    db.add(ProviderAttempt(run_id=run.id, provider=row.provider, outcome=outcome.kind, duration_ms=duration,
                           detail=outcome.detail or None, cost_micro=cost_micro, cost_source=cost_source,
                           provider_ref=_provider_ref(response)))
    run.status = "succeeded" if outcome.kind == "succeeded" else TERMINAL_BY_OUTCOME[outcome.kind]
    run.charged_micro = settled
    run.provider_cost_micro = cost_micro
    run.duration_ms = duration
    run.finished_at = datetime.now(timezone.utc)
    if run.status == "succeeded":
        run.result = adapter.normalize(response)
    else:
        run.error_code = outcome.kind if outcome.kind.startswith("provider") or outcome.kind == "no_match" else "provider_error"
        run.error_message = outcome.detail or "The provider call failed."
    db.commit()
    try:
        referrals.record_commission(db, run)
    except Exception:
        log.exception("referral commission failed run=%s", run.id)
    return run


def run_existing(db: Session, run: ApiRun) -> ApiRun:
    """Execute a persisted run: the waterfall, the reservations, the ledger;
    then the workspace bookkeeping a finished run feeds (touches, table rows)."""
    access.set_actor(db, run.acting_user_id)
    if run.endpoint:
        return _run_endpoint(db, run)
    try:
        run = _run_capability(db, run)
        if (run.routing_opts or {}).get("tables"):
            try:
                sendguard.record(db, run)
            except Exception:
                log.exception("touch index failed run=%s", run.id)
                db.rollback()
            tables.after_run(db, run)
    finally:
        try:
            attachments.redact_run(db, run)
        except Exception:
            log.exception("attachment redaction failed run=%s", run.id)
            db.rollback()
    return run


def _known_subject(db: Session, run: ApiRun) -> ApiRun | None:
    """Answer an enrichment from the result the workspace saved into a table
    row in the last 30 days: charged nothing, and the answer says where from."""
    opts = run.routing_opts or {}
    if not opts.get("tables") or opts.get("provider") not in (None, "auto"):
        return None
    known = tables.known_result(db, run)
    if known is None or optouts.answer_refused(db, run.capability, known["prior"].result):
        return None
    prior = known["prior"]
    run.status, run.provider = "succeeded", prior.provider
    run.result = dict(prior.result)
    run.routing_reason = (f"{tables.KNOWN_PREFIX}answered from table {known['table']} row {known['key']}, "
                          f"saved {known['saved_at'][:10]} from {prior.id}; pass routing.fresh=true to buy it again")
    run.routing_opts = {**opts, "known_source": {"table": known["table"], "key": known["key"],
                                                 "run_id": prior.id, "saved_at": known["saved_at"]}}
    run.quoted_micro = run.charged_micro = run.provider_cost_micro = run.duration_ms = 0
    run.finished_at = datetime.now(timezone.utc)
    db.commit()
    return run


RAW_COST_FIELDS: dict[str, tuple[str, ...]] = {
    "dataforseo": ("responses.*.body.cost", "responses.*.body.tasks.*.cost",
                   "responses.*.body.tasks.*.result.*.money_spent"),
    "apify": ("run", "resolution_cost_micro", "search_cost_micro"),
    "fireround": ("run", "fireround.credits"),
    "namecom": ("**.purchasePrice", "**.renewalPrice", "totalPaid", "_registrar_price", "_years"),
    "leadmagic": ("credits_consumed",),
    "apollo": ("**.credits_consumed",),
    "dataforb2b": ("**.credits_used",),
    "exa": ("costDollars",),
    "firecrawl": ("**.creditsUsed", "**.creditsCost"),
    "scrapecreators": ("credits_charged", "credits_remaining"),
    "millionverifier": ("credits",),
    "fundable": ("meta.credits_used", "meta.purchased_credits_remaining", "meta.monthly_credits_remaining"),
    "aviato": ("creditsCost",),
    "upspring": ("creditsCost",),
    "routergrowth": ("_cost_micro", "_price_micro"),
}
RAW_MAX_BYTES = 256_000


def _drop(v, path: list[str]):
    """v without the field at path, rebuilt only along it: the response itself is never edited."""
    head, rest = path[0], path[1:]
    if head == "**":
        if isinstance(v, dict):
            return {k: _drop(x, path) for k, x in v.items() if k != rest[0]}
        return [_drop(x, path) for x in v] if isinstance(v, list) else v
    if head == "*":
        return [_drop(x, rest) for x in v] if isinstance(v, list) else v
    if not isinstance(v, dict) or head not in v:
        return v
    if not rest:
        return {k: x for k, x in v.items() if k != head}
    return {**v, head: _drop(v[head], rest)}


def without_upstream_cost(provider: str, payload):
    """The answering provider's payload minus the fields that state what the call cost."""
    for path in RAW_COST_FIELDS.get(provider, ()):
        payload = _drop(payload, path.split("."))
    return payload


def raw_block(provider: str, payload: dict, removed: int) -> dict:
    """response.include_raw: the answering provider's own payload next to the
    normalized result, minus what the call cost upstream (RAW_COST_FIELDS).
    Left out when the opt-out scrub removed someone (the raw payload still
    names them) or when it is too large to store with the run."""
    if removed:
        return {"raw_note": "raw payload withheld: it names people who opted out of RouterGrowth lookups"}
    raw = without_upstream_cost(provider, payload or {})
    if len(json.dumps(raw, default=str)) > RAW_MAX_BYTES:
        return {"raw_note": f"raw payload withheld: larger than {RAW_MAX_BYTES // 1000} kB"}
    return {"raw": raw}


def _opted_out_miss(db: Session, run: ApiRun) -> ApiRun:
    """A lookup about someone who opted out with RouterGrowth: no provider call, no charge."""
    run.status, run.error_code, run.error_message = "no_match", "no_match", optouts.LOOKUP_NOTE
    run.routing_reason = "privacy opt-out: the input names a person who opted out of lookups"
    run.quoted_micro = run.charged_micro = run.provider_cost_micro = run.duration_ms = 0
    run.finished_at = datetime.now(timezone.utc)
    db.commit()
    return run


def _run_capability(db: Session, run: ApiRun) -> ApiRun:
    if optouts.lookup_refused(db, run.capability, run.input or {}):
        return _opted_out_miss(db, run)
    if _known_subject(db, run) is not None:
        return run
    organization_id, capability, payload = run.organization_id, run.capability, dict(run.input or {})
    routing_opts = {k: v for k, v in (run.routing_opts or {}).items() if k != "skipped"}
    max_cost_micro = _max_cost_micro(routing_opts)
    candidates, strategy, skipped = plan(db, organization_id, capability, routing_opts,
                                         input_quoter(db, organization_id, capability, payload),
                                         input_covers(db, organization_id, capability, payload))
    if skipped or "skipped" in (run.routing_opts or {}):
        run.routing_opts = {**routing_opts, **({"skipped": skipped} if skipped else {})}
    run.routing_reason = candidates[0].reason
    if capability in INPUT_PRICED_CAPS and len(candidates) > 1 and strategy in ("best_value", "cheapest"):
        candidates = _order_by_quote(capability, payload, candidates, routing_opts.get("prefer"))
    bps = pricing.workspace_markup_bps(db, organization_id)
    bill_on_no_match = bool(CAPABILITIES[capability]["billing"].get("bill_on_no_match"))
    filters = search_filters.parse(capability, payload)
    screened_out = False
    opted_out = False
    prior = None if bill_on_no_match else _recent_miss(db, run, candidates)
    if prior is not None:
        at = prior.finished_at.isoformat(timespec="seconds")
        run.status, run.provider, run.error_code = "no_match", prior.provider, "no_match"
        run.error_message = (f"No result matched the input. The same input missed at {at} ({prior.id}) and was not "
                             f"run again; nothing was charged. Pass routing.fresh=true to force a new attempt.")
        run.routing_reason = f"{REPEAT_PREFIX}{prior.id}: every provider for this input answered no_match at {at}"
        run.charged_micro = run.provider_cost_micro = run.duration_ms = 0
        run.finished_at = datetime.now(timezone.utc)
        db.commit()
        return run
    run.status = "running"
    db.commit()

    wallet = billing.get_or_create_wallet(db, organization_id)

    trail: list[tuple[str, str]] = []
    last_outcome: Outcome | None = None
    last_response = None
    settled_micro = 0
    total_duration = 0
    total_cost = 0
    first_reason = candidates[0].reason
    skipped_error: ApiError | None = None

    for choice_ in candidates:
        if choice_.platform_funded and provider_budget.exhausted(db, choice_.provider):
            skipped_error = err("provider_not_available", provider_budget.spent_note(choice_.provider))
            continue
        adapter = get_adapter(choice_.provider, capability)
        adapter.context = {"organization_id": organization_id, "api_key_id": run.api_key_id,
                           "environment": run.environment,
                           "resources": ResourceStore(db, organization_id, choice_.provider),
                           "markup_bps": bps, "max_cost_micro": max_cost_micro}
        try:
            payload = adapter.validate_input(capability, payload)
        except ApiError as e:
            if not trail and (e.code == "invalid_request" or choice_ is candidates[-1]):
                run.status = "failed"
                run.finished_at = datetime.now(timezone.utc)
                db.commit()
                raise _refusal_with_cap_note(e, skipped, capability, strategy, routing_opts, max_cost_micro, bps, payload)
            skipped_error = e
            continue

        try:
            pacing.check(db, run, capability, payload)
        except ApiError as e:
            if not trail:
                run.status, run.error_code, run.error_message = "blocked", e.code, e.message
                run.quoted_micro, run.charged_micro = 0, 0
                run.finished_at = datetime.now(timezone.utc)
                db.commit()
                raise
            break

        quote = adapter.quote(capability, payload)
        quoted = 0 if not choice_.platform_funded else pricing.at_workspace_markup(quote.price_micro, bps)
        if max_cost_micro is not None and quoted > max_cost_micro:
            skipped_error = err("cost_limit_exceeded",
                                f"{choice_.provider} quotes ${billing.from_micro(quoted)} for this call, above "
                                f"max_cost ${billing.from_micro(max_cost_micro)}. Raise max_cost, lower the limit, "
                                f"or pick a cheaper platform; inspect shows the price per platform.",
                                {"provider": choice_.provider, "quoted": billing.from_micro(quoted),
                                 "max_cost": billing.from_micro(max_cost_micro)})
            if not trail and choice_ is candidates[-1]:
                _finish_failed(db, run, "failed", skipped_error)
                raise skipped_error
            continue
        reservation = None
        if quoted > 0:
            try:
                guards.check(db, organization_id, _hold_micro(quoted, max_cost_micro))
            except ApiError as e:
                if not trail:
                    run.status, run.error_code, run.error_message = "blocked", e.code, e.message
                    run.finished_at = datetime.now(timezone.utc)
                    db.commit()
                    raise
                break
            try:
                reservation = billing.reserve(db, wallet.id, run.id,
                                              _hold_micro(quoted, max_cost_micro))
            except ApiError as e:
                if not trail:
                    run.status, run.error_code, run.error_message = "failed", e.code, e.message
                    run.finished_at = datetime.now(timezone.utc)
                    db.commit()
                    raise
                break

        run.provider = choice_.provider
        run.quoted_micro = quoted
        run.platform_funded = choice_.platform_funded
        if reservation:
            run.status = "reserved"
            db.commit()
        run.status = "running"
        db.commit()

        try:
            response = adapter.execute(capability, payload, None)
            outcome = adapter.classify(capability, response)
        except ApiError as e:
            if reservation:
                billing.release(db, reservation.id)
                reservation = None
            response = None
            outcome = Outcome("provider_error", billable=False,
                              detail=getattr(e, "message", None) or "provider adapter error")
        except httpx.TransportError as e:
            log.warning("provider connection failed run=%s provider=%s: %r", run.id, choice_.provider, e)
            if reservation:
                billing.release(db, reservation.id)
                reservation = None
            response = None
            outcome = Outcome("provider_error", billable=False,
                              detail=f"{choice_.provider} connection failed ({e.__class__.__name__}). "
                                     f"You were not charged.")
        except Exception:
            log.exception("adapter crash run=%s provider=%s", run.id, choice_.provider)
            if reservation:
                billing.release(db, reservation.id)
                reservation = None
            response = None
            outcome = Outcome("provider_error", billable=False,
                              detail="The provider adapter failed unexpectedly. You were not charged.")

        if filters and outcome.kind == "succeeded":
            outcome = search_filters.screen(adapter, capability, response, filters, outcome, choice_.provider)
            screened_out = screened_out or outcome.kind == "no_match"
        if outcome.kind == "succeeded" and capability in optouts.SUBJECT_CAPS:
            try:
                answer = adapter.normalize(capability, response)
            except Exception:
                answer = None
            if optouts.answer_refused(db, capability, answer):
                outcome = Outcome("no_match", billable=False, detail="the answer is a person who opted out")
                opted_out = True

        duration = response.duration_ms if response else 0
        total_duration += duration
        cost_micro, cost_source = _provider_cost(adapter, capability, payload, response)
        total_cost += cost_micro or 0

        if reservation:
            if outcome.billable:
                floor = quoted
                delivered = getattr(adapter, "delivered_price_micro", None)
                if delivered is not None:
                    d = delivered(capability, payload, response)
                    if d is not None:
                        floor = min(quoted, pricing.at_workspace_markup(d, bps))
                charged = _charge_micro(floor, cost_micro, reservation.amount_micro, max_cost_micro, bps)
                billing.settle(db, reservation.id, charged)
                settled_micro = charged
                try:
                    stripe_gateway.maybe_auto_topup(db, organization_id)
                except Exception:
                    log.exception("auto top-up check failed org=%s", organization_id)
            else:
                billing.release(db, reservation.id)
        db.add(ProviderAttempt(run_id=run.id, provider=choice_.provider, outcome=outcome.kind,
                               duration_ms=duration, detail=outcome.detail or None,
                               cost_micro=cost_micro, cost_source=cost_source,
                               provider_ref=_provider_ref(response)))
        trail.append((choice_.provider, outcome.kind))
        last_outcome, last_response = outcome, response
        db.commit()
        metrics.note_attempt(choice_.provider, capability, outcome.kind)

        if outcome.kind == "succeeded" or opted_out:
            break
        if outcome.kind == "no_match" and (bill_on_no_match or outcome.billable):
            break

    if last_outcome is None:
        run.status = "failed"
        run.finished_at = datetime.now(timezone.utc)
        db.commit()
        raise _refusal_with_cap_note(skipped_error or err("provider_not_available",
                                                          f"No provider could accept this input for '{capability}'."),
                                     skipped, capability, strategy, routing_opts, max_cost_micro, bps, payload)

    if last_outcome.kind == "succeeded":
        run.status = "succeeded"
    elif any(kind == "no_match" for _, kind in trail):
        run.status = "no_match"
    else:
        run.status = TERMINAL_BY_OUTCOME[last_outcome.kind]

    run.charged_micro = settled_micro
    run.provider_cost_micro = total_cost
    run.duration_ms = total_duration
    run.finished_at = datetime.now(timezone.utc)
    if len(trail) > 1:
        run.routing_reason = (f"{first_reason}; waterfall: "
                              + " → ".join(f"{p} {k}" for p, k in trail))
    if run.status == "succeeded":
        run.result = adapter.normalize(capability, last_response)
        if filters:
            run.result = search_filters.apply(run.result, filters, run.provider)
        run.result, removed = optouts.scrub_list(db, capability, run.result)
        if routing_opts.get("include_raw"):
            run.result = {**run.result, **raw_block(run.provider, last_response.payload, removed)}
    elif run.status == "no_match" and opted_out:
        run.error_code, run.error_message = "no_match", optouts.LOOKUP_NOTE
    elif run.status == "no_match":
        run.error_code = "no_match"
        run.error_message = ("No result matched the input. The search ran and is billed as a search on this capability; "
                             "the empty result is the finding." if settled_micro else "No result matched the input.")
        if settled_micro and capability == "web.scrape":
            run.error_message = (f"No usable page: {last_outcome.detail or 'empty page'}. The page was fetched, "
                                 f"so the scrape is billed; a timeout or provider error is not.")
        if screened_out:
            run.error_message = f"{run.error_message} {search_filters.miss_note(filters)}"
        unanswered = list(dict.fromkeys(p for p, k in trail if k in FAILED_OUTCOMES))
        if unanswered and not bill_on_no_match:
            answered = list(dict.fromkeys(p for p, k in trail if k not in FAILED_OUTCOMES))
            run.error_code = "no_match_partial_coverage"
            run.error_message = (f"No result matched the input, but coverage is partial: {', '.join(unanswered)} "
                                 f"did not answer, so this covers only {', '.join(answered)}. It is not evidence "
                                 f"that nothing exists; see coverage.providers_failed, and retry later.")
    else:
        run.error_code = last_outcome.kind if last_outcome.kind.startswith("provider") else "provider_error"
        run.error_message = last_outcome.detail or "The provider call failed."
    if run.status in ("no_match", "failed", "timed_out") and not settled_micro and not opted_out:
        note = excluded_fallbacks_note(capability, strategy, routing_opts, max_cost_micro, [p for p, _ in trail], bps, payload)
        if note:
            run.error_message = f"{run.error_message} {note}"
    db.commit()
    try:
        referrals.record_commission(db, run)
    except Exception:
        log.exception("referral commission failed run=%s", run.id)
    return run
