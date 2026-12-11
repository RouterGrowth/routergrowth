"""Raw provider endpoints: the long tail behind the routed catalog."""

import json
import logging
import re
from datetime import datetime, timezone
from functools import lru_cache

import httpx
from sqlalchemy import func
from sqlalchemy.orm import Session

from . import billing, composio_actions
from .catalog import PROVIDERS, account_active
from .config import get_settings
from .models import ProviderEndpoint

log = logging.getLogger("routergrowth.endpoints")

RAW_PROVIDERS: dict[str, dict] = {
    "dataforseo":     {"base": "https://api.dataforseo.com", "body": "task"},
    "apify":          {"base": "https://api.apify.com/v2", "body": "actor_input"},
    "leadmagic":      {"base": "https://api.leadmagic.io/v1", "body": "json"},
    "tomba":          {"base": "https://api.tomba.io/v1", "body": "json"},
    "hunter":         {"base": "https://api.hunter.io/v2", "body": "json"},
    "findymail":      {"base": "https://app.findymail.com", "body": "json"},
    "millionverifier": {"base": "https://api.millionverifier.com", "body": "json"},
    "exa":            {"base": "https://api.exa.ai", "body": "json"},
    "firecrawl":      {"base": "https://api.firecrawl.dev/v1", "body": "json"},
    "predictleads":   {"base": "https://predictleads.com/api/v3", "body": "json"},
    "scrapecreators": {"base": "https://api.scrapecreators.com", "body": "json"},
    "tikhub":         {"base": "https://api.tikhub.io", "body": "json"},
    "usaspending":    {"base": "https://api.usaspending.gov/api/v2", "body": "json"},
    "usajobs":        {"base": "https://data.usajobs.gov/api", "body": "json"},
    "grantsgov":      {"base": "https://api.grants.gov/v1/api", "body": "json"},
    "federalregister": {"base": "https://www.federalregister.gov/api/v1", "body": "json"},
    "rechercheentreprises": {"base": "https://recherche-entreprises.api.gouv.fr", "body": "json"},
    "bodacc":         {"base": "https://bodacc-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/annonces-commerciales", "body": "json"},
    "decp":           {"base": "https://tabular-api.data.gouv.fr/api/resources/22847056-61df-452d-837d-8b8ceadbfc52", "body": "json"},
    "boamp":          {"base": "https://boamp-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/boamp", "body": "json"},
    "francetravail":  {"base": "https://api.francetravail.io/partenaire/offresdemploi/v2", "body": "json"},
    "apollo":         {"base": "https://api.apollo.io/api/v1", "body": "json"},
    "rb2b":           {"base": "https://api.rb2b.com/api/v1", "body": "json"},
}

RAW_EXCLUDED: dict[str, str] = {
    "bloomberry": "its data is served through normalized capabilities; use company.technologies, technology.changes and technology.customers.",
    "fundable": "its data is served through normalized capabilities; use funding.companies, funding.people, investor.search, investor.profile and investor.people.",
    "fal": "fal's terms prohibit exposing its API raw; use creative.image and creative.video.",
    "agentmail": "inboxes live in the platform account and are namespaced per workspace; "
                 "use email.domain, email.inbox, email.inboxes, email.send and email.messages.",
    "mailivery": "warm-ups run in the platform account on inboxes the workspace owns; "
                 "use email.warmup and email.warmup_status.",
    "namecom": "domains register in the platform account with ownership tracked per workspace; "
               "use domain.search, domain.register and domain.dns.",
    "unipile": "LinkedIn, Instagram and WhatsApp accounts connect into the platform subscription with ownership tracked per workspace; "
               "use linkedin.accounts, linkedin.account, linkedin.search, linkedin.invite, linkedin.invitations_sent, linkedin.message and linkedin.messages, "
               "instagram.accounts, instagram.account, instagram.profile, instagram.message and instagram.messages; "
               "whatsapp.accounts, whatsapp.account, whatsapp.profile, whatsapp.message and whatsapp.messages.",
    "supermemory": "memories live in the platform's Supermemory organization under a container tag per workspace; "
                   "use memory.add, memory.search, memory.profile, memory.list and memory.forget.",
    "routergrowth": "first-party capability, there is no upstream API.",
    "tinyfish": "agent runs bill per step on the platform wallet, and the account's vault and browser profiles must stay out of reach; "
                "use web.agent.",
}


def raw_status(provider: str) -> str:
    """live: raw calls execute now. ready: endpoints listed, account pending.
    excluded: never raw (terms or tenancy). unknown: not a catalog provider."""
    if provider in RAW_EXCLUDED:
        return "excluded"
    if not _raw_capable(provider) or provider not in PROVIDERS:
        return "unknown"
    return "live" if raw_live(provider) else "ready"


def _raw_capable(provider: str) -> bool:
    """A generic HTTP profile here, or an app whose Composio actions run on
    the workspace's own connection (app/composio_actions.py)."""
    return provider in RAW_PROVIDERS or composio_actions.is_app(provider)


def _credentialed(provider: str) -> bool:
    from .adapters import LIVE_ADAPTERS
    entry = LIVE_ADAPTERS.get(provider)
    return bool(entry and entry[2](get_settings()))


def raw_live(provider: str) -> bool:
    """Raw execution needs live mode, an active platform account and a
    credential. There is no mock for raw endpoints: nothing to normalize."""
    return (_raw_capable(provider) and get_settings().enable_live_providers
            and account_active(provider) and _credentialed(provider))


def get_endpoint(db: Session, provider: str, endpoint: str) -> ProviderEndpoint | None:
    return db.query(ProviderEndpoint).filter_by(provider=provider, endpoint=endpoint).first()


def endpoint_count(db: Session, provider: str, active_only: bool = True) -> int:
    q = db.query(func.count(ProviderEndpoint.id)).filter(ProviderEndpoint.provider == provider)
    if active_only:
        q = q.filter(ProviderEndpoint.status == "active")
    return int(q.scalar() or 0)


def counts_by_provider(db: Session) -> dict[str, int]:
    rows = (db.query(ProviderEndpoint.provider, func.count(ProviderEndpoint.id))
            .filter(ProviderEndpoint.status == "active").group_by(ProviderEndpoint.provider).all())
    return {p: int(n) for p, n in rows}


def list_endpoints(db: Session, provider: str, q: str = "", limit: int = 50, offset: int = 0) -> list[ProviderEndpoint]:
    query = db.query(ProviderEndpoint).filter_by(provider=provider, status="active")
    if q:
        like = f"%{q.lower()}%"
        query = query.filter((func.lower(ProviderEndpoint.endpoint).like(like))
                             | (func.lower(ProviderEndpoint.title).like(like)))
    return query.order_by(ProviderEndpoint.endpoint).offset(offset).limit(min(limit, 200)).all()


def registry_version(db: Session) -> tuple[int, str]:
    """Cheap change stamp for the discover index: (row count, latest sync)."""
    n, latest = db.query(func.count(ProviderEndpoint.id), func.max(ProviderEndpoint.synced_at)).one()
    return int(n or 0), str(latest or "")


def upsert(db: Session, provider: str, endpoint: str, **fields) -> ProviderEndpoint:
    row = get_endpoint(db, provider, endpoint)
    now = datetime.now(timezone.utc)
    if row is None:
        row = ProviderEndpoint(provider=provider, endpoint=endpoint, **fields)
        row.synced_at = now
        db.add(row)
    else:
        for k, v in fields.items():
            if k == "input" and v is None and row.input:
                continue
            setattr(row, k, v)
        row.synced_at = now
        row.status = fields.get("status", "active")
    return row


def summary_for_page(provider: str) -> dict:
    """Endpoint count and raw status for the server-rendered provider pages
    (their own session: templates have none)."""
    from .db import SessionLocal
    status = raw_status(provider)
    n = 0
    if status in ("live", "ready"):
        db = SessionLocal()
        try:
            n = endpoint_count(db, provider)
        except Exception:
            log.exception("endpoint count failed for %s", provider)
        finally:
            db.close()
    return {"count": n, "status": status, "reason": RAW_EXCLUDED.get(provider)}


@lru_cache(maxsize=1)
def _wrapped_index() -> dict[tuple[str, str], list[str]]:
    """(provider, endpoint) → capabilities whose live adapter calls that
    endpoint. Built from the adapters' own routing tables so it can't drift."""
    from .adapters import LIVE_ADAPTERS, _module
    out: dict[tuple[str, str], list[str]] = {}

    def add(provider: str, path: str, cap: str) -> None:
        key = (provider, path)
        if cap not in out.setdefault(key, []):
            out[key].append(cap)

    for provider in LIVE_ADAPTERS:
        mod = _module(provider)
        if mod is None:
            continue
        actors = getattr(mod, "ACTORS", None)
        if actors is not None:
            for cap, table in actors.items():
                for entry in table.values():
                    actor = entry[0] if isinstance(entry, tuple) else entry
                    add(provider, "/" + str(actor).replace("~", "/"), cap)
            continue
        routes = getattr(mod, "ROUTES", None)
        if routes is not None and provider == "tikhub":
            for cap, table in routes.items():
                for steps in table.values():
                    for step in steps:
                        add(provider, step[1], cap)
            continue
        if routes and all(isinstance(t, dict) for t in routes.values()):
            for cap, table in routes.items():
                for path, _ in table.values():
                    add(provider, path, cap)
            continue
        prefix = "/v3" if provider == "dataforseo" else ""
        for cap, paths in (getattr(mod, "ENDPOINTS", {}) or {}).items():
            for path in paths:
                add(provider, prefix + path, cap)
    return out


def wrapped_by(provider: str, endpoint: str) -> list[str]:
    return list(_wrapped_index().get((provider, endpoint), []))


_HTML = re.compile(r"<[^>]+>")


def strip_html(text: str | None, limit: int = 400) -> str:
    if not text:
        return ""
    t = _HTML.sub(" ", str(text)).replace("‌", "").replace("&nbsp;", " ")
    t = re.sub(r"\s+", " ", t).strip()
    return t[:limit].rstrip() + ("…" if len(t) > limit else "")


def _apify_actor_id(endpoint: str) -> str:
    return endpoint.strip("/").replace("/", "~", 1)


def fetch_apify_input_schema(endpoint: str) -> dict | None:
    """The actor's input schema from its default build (public, no token)."""
    r = httpx.get(f"{RAW_PROVIDERS['apify']['base']}/acts/{_apify_actor_id(endpoint)}/builds/default",
                  timeout=30)
    if r.status_code >= 400:
        return None
    raw = (r.json().get("data") or {}).get("inputSchema")
    if not raw:
        return None
    try:
        schema = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return actor_schema_to_spec(schema)


def actor_schema_to_spec(schema: dict) -> dict:
    props = {}
    for name, p in (schema.get("properties") or {}).items():
        if not isinstance(p, dict):
            continue
        entry = {"type": p.get("type")}
        if p.get("title"):
            entry["title"] = p["title"]
        if p.get("description"):
            entry["description"] = strip_html(p["description"], 240)
        for k in ("default", "prefill", "enum", "minimum", "maximum"):
            if k in p:
                entry[k] = p[k]
        props[name] = entry
    return {"pathParams": {}, "queryParams": {}, "bodyType": "actor_input",
            "body": {"type": "object", "properties": props, "required": schema.get("required") or []}}


_PLACEHOLDER = {"array": [], "object": {}, "integer": 1, "number": 1, "boolean": False, "string": "..."}


def _example_value(field: dict):
    """One value for a field: the provider's prefill or default, the first
    enum member, or a placeholder by type."""
    for key in ("prefill", "default", "example"):
        if field.get(key) not in (None, "", [], {}):
            return field[key]
    if field.get("enum"):
        return field["enum"][0]
    t = field.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    return _PLACEHOLDER.get(str(t), "...")


def example_input(row: ProviderEndpoint) -> dict:
    """The example run input: the provider's own when the spec has one,
    otherwise every required body field (and any prefilled optional one)
    filled from prefill, default, enum or a placeholder, so the run hint
    is never an empty object."""
    if row.example:
        return row.example
    spec = row.input if isinstance(row.input, dict) else {}
    body = spec.get("body") if isinstance(spec.get("body"), dict) else {}
    props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
    required = [k for k in (body.get("required") or []) if k in props]
    out = {k: _example_value(props[k]) for k in required}
    for k, f in props.items():
        if k not in out and isinstance(f, dict) and f.get("prefill") not in (None, "", [], {}):
            out[k] = f["prefill"]
    return out


def field_lines(row: ProviderEndpoint, names: list[str] | None = None) -> list[str]:
    """'name (type, required): description' per body field, for error
    messages and hints; `names` restricts to those fields."""
    spec = row.input if isinstance(row.input, dict) else {}
    body = spec.get("body") if isinstance(spec.get("body"), dict) else {}
    props = body.get("properties") if isinstance(body.get("properties"), dict) else {}
    required = set(body.get("required") or [])
    lines = []
    for name, f in props.items():
        if names is not None and name not in names:
            continue
        if not isinstance(f, dict):
            continue
        t = f.get("type")
        t = "/".join(x for x in t if x != "null") if isinstance(t, list) else (t or "any")
        head = f"{name} ({t}{', required' if name in required else ''})"
        desc = str(f.get("description") or f.get("title") or "").strip()
        lines.append(f"{head}: {desc}" if desc else head)
    return lines


def apify_min_max_cost() -> str:
    """At the
    pay-per-call rate, the highest a workspace settles at, so it covers every one."""
    from .pricing import PAYG_MARKUP_BPS
    cents = -(-1_000_000 * max(get_settings().cost_plus_markup_bps, PAYG_MARKUP_BPS) // 10_000 // 10_000)
    return f"{cents / 100:.2f}"


def suggested_max_cost(row: ProviderEndpoint) -> str:
    """Priced by the catalog."""
    if row.provider == "apify" and (row.cost or {}).get("model") == "per_event":
        return apify_min_max_cost()
    if fixed_price(row):
        from .pricing import cost_at_markup
        cents = -(-cost_at_markup(estimate_micro(row, row.example) or 0) // 10_000)
        return f"{max(cents, 10) / 100:.2f}"
    return "0.10"


def ensure_input(db: Session, row: ProviderEndpoint) -> dict | None:
    """The input spec, fetched on first inspect for lazily-loaded providers."""
    if row.input is not None:
        return row.input
    if row.provider == "apify":
        try:
            spec = fetch_apify_input_schema(row.endpoint)
        except httpx.HTTPError:
            log.warning("apify input schema fetch failed for %s", row.endpoint)
            spec = None
        if spec:
            row.input = spec
            db.commit()
        return spec
    return None


DFS_ROW_RATES = {"dataforseo_labs": (0, 0), "backlinks": (0, 0)}
DFS_ROW_RATES_BY_PATH = {"/historical_rank_overview/": (120_000, 1_200),
                         "/domain_analytics/technologies/domain_technologies/": None,
                         "/domain_analytics/technologies/": (12_000, 1_200)}
DFS_UNKNOWN_ROW_MICRO = 0
_DFS_DEFAULT_LIMIT = re.compile(r"default value:\s*(\d+)")


def row_rates(row: ProviderEndpoint) -> tuple[int, int] | None:
    """(per task, per row) provider cost when the endpoint is priced by the row."""
    if row.provider != "dataforseo" or (row.cost or {}).get("model") != "per_task":
        return None
    for part, rates in DFS_ROW_RATES_BY_PATH.items():
        if part in row.endpoint:
            return rates
    parts = row.endpoint.strip("/").split("/")
    rates = DFS_ROW_RATES.get(parts[1]) if len(parts) > 1 else None
    if rates is None and not _is_dfs_serp(row) and "limit" in _body_props(row):
        rates = (int((row.cost or {}).get("estimate_micro") or 0), DFS_UNKNOWN_ROW_MICRO)
    return rates


def _task_rows(row: ProviderEndpoint, task) -> int:
    """Rows one task may bill: its limit (else the endpoint's default), or the
    longest input list on a bulk endpoint, which bills a row per item sent."""
    task = task if isinstance(task, dict) else {}
    props = _body_props(row)
    if "limit" in props:
        limit = _positive_int(task.get("limit"))
        if limit:
            return limit
        m = _DFS_DEFAULT_LIMIT.search((props["limit"] or {}).get("description") or "")
        return int(m.group(1)) if m else 100
    return max([len(v) for v in task.values() if isinstance(v, list)] or [1])


DFS_SERP_PAGE_MICRO = 0
DFS_SERP_ADDON_MICRO = 0
DFS_SERP_PAA_CLICK_MICRO = 0
_DFS_DEFAULT_DEPTH = re.compile(r"default value[^:]*:\s*(\d+)")


def _positive_int(value) -> int | None:
    """A positive count, also from a numeric string: DataForSEO takes "6000"
    as a limit, so a string must not hold for the default rows."""
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _body_props(row: ProviderEndpoint) -> dict:
    spec = row.input if isinstance(row.input, dict) else {}
    body = spec.get("body")
    return (body.get("properties") or {}) if isinstance(body, dict) else {}


def _serp_task_micro(row: ProviderEndpoint, task) -> int | None:
    """What one SERP task costs beyond a default page, or None when it asks
    for nothing more than that page (the flat estimate stands)."""
    from .adapters.dataforseo import OPERATOR_MULTIPLIER, OPERATOR_RE
    task = task if isinstance(task, dict) else {}
    props = _body_props(row)
    pages = 1
    depth = _positive_int(task.get("depth"))
    if depth and "depth" in props:
        m = _DFS_DEFAULT_DEPTH.search((props["depth"] or {}).get("description") or "")
        page = int(m.group(1)) if m else 10
        pages = -(-depth // max(1, page))
    pages *= _positive_int(task.get("max_crawl_pages")) or 1
    operator = OPERATOR_MULTIPLIER if OPERATOR_RE.search(str(task.get("keyword") or "")) else 1
    addons = DFS_SERP_ADDON_MICRO * sum(1 for k in ("calculate_rectangles", "load_async_ai_overview") if task.get(k))
    addons += DFS_SERP_PAA_CLICK_MICRO * (_positive_int(task.get("people_also_ask_click_depth")) or 0)
    if pages == 1 and operator == 1 and not addons:
        return None
    return DFS_SERP_PAGE_MICRO * pages * operator + addons


def _is_dfs_serp(row: ProviderEndpoint) -> bool:
    return (row.provider == "dataforseo" and (row.cost or {}).get("model") == "per_task"
            and row.endpoint.startswith("/v3/serp/"))


def fixed_price(row: ProviderEndpoint) -> bool:
    """True when the rate card is the exact price of every billed call (RB2B's
    credits per lookup), not an estimate that real usage can come in under."""
    return bool((row.cost or {}).get("fixed"))


def priced_by_input(row: ProviderEndpoint, body) -> bool:
    """True when the estimate for this input is the provider's real bill: its
    rate card for what was asked (rows, pages, operators) or a fixed per-call
    price, not a provisional flat guess. A max_cost under it would cap the
    charge below the provider's bill."""
    if row_rates(row) or fixed_price(row):
        return True
    if _is_dfs_serp(row):
        return any(_serp_task_micro(row, t) is not None for t in (body if isinstance(body, list) else [body]))
    return False


def estimate_micro(row: ProviderEndpoint, body) -> int | None:
    """Rate-card estimate of one call, or None when the provider gives none.
    A DataForSEO call with several tasks multiplies the per-task estimate; on
    a row-priced endpoint each task adds its rows, doubled with clickstream;
    on a SERP endpoint each task pays its pages, operator and options."""
    cost = row.cost or {}
    est = cost.get("estimate_micro")
    if est is None:
        return None
    if _is_dfs_serp(row):
        tasks = body if isinstance(body, list) else [body]
        return sum(max(int(est), _serp_task_micro(row, t) or 0) for t in tasks)
    rates = row_rates(row)
    if rates:
        per_task, per_row = rates
        tasks = body if isinstance(body, list) else [body]
        return sum((per_task + per_row * _task_rows(row, t))
                   * (2 if isinstance(t, dict) and t.get("include_clickstream_data") else 1) for t in tasks)
    tasks = len(body) if isinstance(body, list) else 1
    return int(est) * max(1, tasks)


def hold_micro(row: ProviderEndpoint, body, max_cost_micro: int | None) -> int:
    """The pre-call hold, in list terms: the priced estimate (the rate card is
    a provider cost, x the markup) x the hold factor, or the configured default
    when the provider has no rate card; never above the caller's max_cost,
    never below the priced estimate itself."""
    from .pricing import cost_at_markup
    settings = get_settings()
    est = estimate_micro(row, body)
    if est == 0:
        return 0
    priced = cost_at_markup(est, settings.cost_plus_markup_bps) if est else None
    hold = (priced * settings.cost_plus_hold_factor_bps // 10_000) if priced else settings.raw_unknown_cost_hold_micro
    if row.provider == "apify" and (row.cost or {}).get("model") == "per_event":
        hold = max(hold, (1_000_000 * settings.cost_plus_markup_bps + 9_999) // 10_000)
    if max_cost_micro is not None:
        hold = min(hold, max_cost_micro)
    if priced:
        hold = max(hold, min(priced, max_cost_micro) if max_cost_micro is not None else priced)
    return max(hold, 0)


def _money(micro: int | None) -> str | None:
    return billing.from_micro(micro) if micro is not None else None


def cost_payload(row: ProviderEndpoint, markup_bps: int | None = None) -> dict:
    """The cost model as the reader's workspace pays it: the lowest plan rate
    by default, the workspace's own rate when inspect answers a signed-in one."""
    from .pricing import SHOWN_MARKUP_BPS, cost_at_markup
    bps = markup_bps or SHOWN_MARKUP_BPS
    scale = lambda m: cost_at_markup(int(m), bps) if m is not None else None
    c = row.cost or {}
    rates = row_rates(row)
    return {
        "model": c.get("model", "unknown"),
        "estimate": _money(scale(rates[0] if rates else c.get("estimate_micro"))),
        "per_result": _money(scale(rates[1] if rates else c.get("per_result_micro"))),
        "currency": "USD",
        "note": ("per task plus per returned row (limit); the provider reports the exact cost of every task and that "
                 "measured cost settles. Set limit to the rows you need: max_cost must cover the estimate for it"
                 if rates else
                 c.get("note") or "settled after the run on the provider's measured cost, capped by the hold"),
        "source": c.get("source", "provisional"),
    }


def endpoint_payload(db: Session, row: ProviderEndpoint, *, full: bool = False, markup_bps: int | None = None) -> dict:
    from . import metrics
    status = raw_status(row.provider)
    if row.status != "active":
        status = "hidden"
    provider_stats = (row.meta or {}).get("stats")
    body = {
        "kind": "endpoint",
        "provider": row.provider,
        "endpoint": row.endpoint,
        "method": row.method,
        "title": row.title,
        "description": row.description,
        "tags": list(row.tags or []),
        "status": status,
        "cost": cost_payload(row, markup_bps),
        "health": metrics.health(db, row.provider, endpoint=row.endpoint, provider_stats=provider_stats),
        "wrapped_by": wrapped_by(row.provider, row.endpoint),
        "source": row.source,
        **({"effect": "destructive" if composio_actions.destructive(row) else "write" if composio_actions.writes(row) else "read"}
           if composio_actions.is_action(row) else {}),
        "synced_at": row.synced_at.isoformat() if row.synced_at else None,
    }
    if full:
        body["input"] = ensure_input(db, row)
        example = example_input(row)
        body["example"] = example or None
        body["billing"] = {
            "unit": "per_call",
            "quote": "none: raw endpoints have no fixed price",
            "hold": _money(hold_micro(row, example, None)),
            "settlement": "the provider's measured cost, at the platform rate, when the provider reports it, "
                          "otherwise the rate-card estimate; never above the hold or your max_cost"
                          + ("; Apify's final bill arrives minutes after the run and adjusts the charge to it"
                             if row.provider == "apify" else ""),
            "failures": "provider errors, timeouts and HTTP 4xx/5xx release the hold",
        }
        body["run"] = {
            "cli": f"routergrowth run -p {row.provider} -e {row.endpoint} -i '{json.dumps(example)}' --max-cost {suggested_max_cost(row)}",
            "http": {"provider": row.provider, "endpoint": row.endpoint, "input": example,
                     "routing": {"max_cost": suggested_max_cost(row)}},
        }
        body["hints"] = endpoint_hints(row, status)
        if status == "excluded":
            body["excluded_reason"] = RAW_EXCLUDED.get(row.provider)
    return body


def endpoint_hints(row: ProviderEndpoint, status: str) -> list[str]:
    hints = composio_actions.hints(row) if composio_actions.is_action(row) else []
    caps = wrapped_by(row.provider, row.endpoint)
    if caps:
        hints.append(f"Wrapped by {', '.join(caps)}: normalized output, a quote before the run and failover "
                     f"across providers. Prefer the capability unless you need {row.provider}'s raw fields.")
    if status == "ready":
        hints.append(f"{row.provider} is listed but its platform account is not open yet: this endpoint "
                     "cannot run today. discover ranks live endpoints first.")
    if row.provider == "apify":
        hints.append("Apify actors bill per result. Keep limits small on the first call (5 to 10) and set "
                     "max_cost: it bounds the actor's maxTotalChargeUsd, enforced by Apify, "
                     f"which refuses caps under $1.00: max_cost must be at least ${apify_min_max_cost()} on pay-per-event actors.")
    if row.provider == "dataforseo":
        hints.append("Pass one task object as input (or an array of up to 10). The provider reports the "
                     "exact cost of every task; that measured cost is what settles.")
    if row.input is None and row.provider == "apify":
        hints.append("Input schema loads from the actor's build on first inspect.")
    if row.provider == "rb2b":
        hints.append("RB2B charges a fixed price per lookup that finds a record; no record found (HTTP 404) comes back "
                     "as a free no_match. max_cost must cover the listed price or the run is refused. Visitor "
                     "identification is three calls: ip_to_company and ip_to_hem on the IP, then "
                     "hem_to_business_profile with the best-scoring md5. The payload is RB2B's own, under data.")
    if row.provider == "usaspending":
        hints.append("USAspending is a public federal API: no charge, no hold. Paths keep their trailing slash. "
                     "Filters follow the USAspending API contracts (agencies, time_period, award_type_codes, "
                     "naics_codes, recipient_search_text); award_type_codes A, B, C, D are contracts.")
    if row.provider == "grantsgov":
        hints.append("Grants.gov is a public federal API: no charge, no hold. search2 returns ids; the agency "
                     "contact, the award ceiling and the full synopsis come from fetchOpportunity on one id. "
                     "Keyword words match any of them: put a phrase in double quotes to require it. "
                     "Save a search as a watch to get only the opportunities posted since the last look.")
    if row.provider == "federalregister":
        hints.append("The Federal Register is a public federal API: no charge, no hold. Filters are query "
                     "parameters written with their brackets, e.g. \"conditions[term]\": \"zero trust\" and "
                     "\"conditions[agencies][]\": [\"homeland-security-department\"] (slugs are listed on the parameter). "
                     "A request for information is a Notice; the comment deadline is on the single document. "
                     "Save a search as a watch to get only the documents published since the last look.")
    if row.provider == "rechercheentreprises":
        hints.append("Recherche d'entreprises is the French state's public company register search: no charge, no hold. "
                     "Filters combine: activite_principale (NAF code with its dot, e.g. 81.21Z), departement or code_postal, "
                     "tranche_effectif_salarie (comma separated INSEE bands: 11 = 10 to 19, 12 = 20 to 49, 21 = 50 to 99). "
                     "A location filter matches any establishment there, not only the head office. Every row is keyed on its "
                     "SIREN, the join key for BODACC, DECP and France Travail. Rows with opposition_diffusion_commerciale true "
                     "have opted out of commercial prospecting: do not contact them. The API allows 7 calls a second.")
    if row.provider in ("bodacc", "boamp"):
        name = "BODACC" if row.provider == "bodacc" else "BOAMP"
        hints.append(f"{name} is a public French dataset on OpenDataSoft: no charge, no hold. Filters go in where, written "
                     "in ODSQL, e.g. registre=\"914175047\" and dateparution>=\"2026-10-01\", or search(objet, \"nettoyage\"); "
                     "order_by=\"dateparution desc\"; limit is at most 100 a page (offset pages further). "
                     f"Save a search as a watch to get only the {'announcements' if row.provider == 'bodacc' else 'notices'} "
                     "published since the last look.")
    if row.provider == "decp":
        hints.append("DECP is the consolidated French award data on data.gouv.fr: no charge, no hold. Filter a column with "
                     "column__exact, __contains, __in (comma separated), __greater or __less, e.g. "
                     "titulaire_id__exact (the winner's SIRET; its first 9 digits are the SIREN), titulaire_activite_code__exact=81.21Z, "
                     "titulaire_region_code__exact=32, codeCPV__exact=90910000; sort with datePublicationDonnees__sort=desc. "
                     "page_size is at most 50. Save a search as a watch to get only the awards added since the last look.")
    if row.provider == "francetravail":
        hints.append("France Travail Offres d'emploi is the French public job board API: no charge, no hold. Every posting "
                     "carries the employer under entreprise (its name is missing when the employer posts anonymously) and its NAF "
                     "sector; match the name to a SIREN with Recherche d'entreprises. "
                     "range pages the results (0-149 is the first 150; at most 150 a call). Save a search as a watch to get "
                     "only the postings published since the last look.")
    hints.append("Set max_cost on every raw run; the hold never exceeds it and neither does the charge.")
    return hints
