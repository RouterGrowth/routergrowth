"""Internal cost ledger: what each call cost us versus what we invoiced."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session, selectinload

from .models import ApiRun, OAuthClient, ProviderAttempt


def via_namer(db: Session):
    """A run -> (name, kind) function: how it came in (ApiRun.credential and
    surface) as the admin page names it, and which side it sits on (interface
    | agent | api | internal | unknown). One query for the OAuth client
    names, so a whole window is named without a lookup per run."""
    from .security import first_party_clients
    first_party = first_party_clients()
    clients = {cid: name for cid, name in db.query(OAuthClient.client_id, OAuthClient.client_name).all()}

    def name(run: ApiRun) -> tuple[str, str]:
        cred, surface = run.credential, run.surface
        if cred is None:
            return ("API key (untracked)", "unknown") if run.api_key_id else ("Dashboard or connector (untracked)", "unknown")
        if surface == "internal":
            return "Site tools", "internal"
        if cred.startswith("loop:"):
            return "Loops", "agent"
        if cred == "session":
            return "Dashboard", "interface"
        if cred.startswith("oauth:"):
            cid = cred[len("oauth:"):]
            if cid in first_party:
                return "RouterGrowth Chat", "agent"
            return f"Connector: {clients.get(cid) or 'unknown client'}", "agent"
        return ("MCP, API key", "agent") if surface == "mcp" else ("REST, API key", "api")
    return name


STREAM_ROWS = 2000


def _money(micro: int | None) -> str:
    return f"{(micro or 0) / 1_000_000:.6f}".rstrip("0").rstrip(".") or "0"


def _bucket() -> dict:
    return {"runs": 0, "billable": 0, "charged_micro": 0, "cost_micro": 0, "unknown_cost": 0}


def _fold(bucket: dict, run: ApiRun) -> None:
    bucket["runs"] += 1
    if run.charged_micro:
        bucket["billable"] += 1
    bucket["charged_micro"] += run.charged_micro or 0
    if run.provider_cost_micro is None:
        bucket["unknown_cost"] += 1
    else:
        bucket["cost_micro"] += run.provider_cost_micro


def _finish(key_name: str, key: str, b: dict) -> dict:
    margin = b["charged_micro"] - b["cost_micro"]
    return {key_name: key, "runs": b["runs"], "billable_runs": b["billable"],
            "charged": _money(b["charged_micro"]), "provider_cost": _money(b["cost_micro"]),
            "margin": _money(margin),
            "markup": round(b["charged_micro"] / b["cost_micro"], 2) if b["cost_micro"] else None,
            "runs_without_cost": b["unknown_cost"]}


def ledger(db: Session, days: int = 30, provider: str | None = None, capability: str | None = None,
           organization_id: str | None = None, via: str | None = None, limit: int = 200) -> dict:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    wanted = [ApiRun.created_at >= since]
    if provider:
        wanted.append(ApiRun.provider == provider)
    if capability:
        wanted.append(ApiRun.capability == capability)
    if organization_id:
        wanted.append(ApiRun.organization_id == organization_id)
    named = via_namer(db)
    how = (ApiRun.credential, ApiRun.surface, ApiRun.api_key_id)

    total, by_provider, by_capability = _bucket(), defaultdict(_bucket), defaultdict(_bucket)
    newest: list[str] = []
    for run in (db.query(ApiRun.id, ApiRun.provider, ApiRun.capability, ApiRun.charged_micro,
                         ApiRun.provider_cost_micro, *how)
                .filter(*wanted).order_by(ApiRun.created_at.desc()).yield_per(STREAM_ROWS)):
        if via and named(run)[0] != via:
            continue
        _fold(total, run)
        _fold(by_provider[run.provider or "none"], run)
        _fold(by_capability[run.capability], run)
        if len(newest) < limit:
            newest.append(run.id)

    sources: dict[str, int] = defaultdict(int)
    for attempt in (db.query(ProviderAttempt.cost_source, *how).join(ApiRun, ApiRun.id == ProviderAttempt.run_id)
                    .filter(*wanted).yield_per(STREAM_ROWS)):
        if not via or named(attempt)[0] == via:
            sources[attempt.cost_source or "unknown"] += 1

    loaded = {r.id: r for r in db.query(ApiRun).options(selectinload(ApiRun.attempts))
              .filter(ApiRun.id.in_(newest))} if newest else {}
    runs = [loaded[i] for i in newest if i in loaded]

    rows = []
    for run in runs:
        rows.append({
            "run_id": run.id, "created_at": run.created_at.isoformat(),
            "organization_id": run.organization_id, "environment": run.environment,
            "capability": run.capability, "endpoint": run.endpoint, "provider": run.provider,
            "status": run.status, "error_code": run.error_code, "duration_ms": run.duration_ms,
            "via": named(run)[0], "via_kind": named(run)[1],
            "charged": _money(run.charged_micro),
            "provider_cost": _money(run.provider_cost_micro) if run.provider_cost_micro is not None else None,
            "margin": _money((run.charged_micro or 0) - run.provider_cost_micro)
                      if run.provider_cost_micro is not None else None,
            "attempts": [{"provider": a.provider, "outcome": a.outcome,
                          "cost": _money(a.cost_micro) if a.cost_micro is not None else None,
                          "cost_source": a.cost_source} for a in sorted(run.attempts, key=lambda a: a.created_at)],
        })
    return {
        "window_days": days, "currency": "USD",
        "totals": _finish("scope", "all", total),
        "by_provider": sorted((_finish("provider", k, b) for k, b in by_provider.items()),
                              key=lambda r: -float(r["charged"])),
        "by_capability": sorted((_finish("capability", k, b) for k, b in by_capability.items()),
                                key=lambda r: -float(r["charged"])),
        "cost_sources": dict(sources),
        "rows": rows,
        "note": "provider_cost is measured when the provider reports it (DataForSEO), estimated from the "
                "published rate card otherwise (Apify actors, LeadMagic credits at the assumed plan rate), "
                "and 0/simulated for sandbox mocks.",
    }
