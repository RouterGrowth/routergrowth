"""Apify's final bill, settled after the run."""
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.orm import Session

from . import billing, pricing
from .config import get_settings
from .models import ApiRun, ProviderAttempt, WalletReservation

log = logging.getLogger("routergrowth.apify_costs")

APIFY_BASE = "https://api.apify.com/v2"
PROVISIONAL = "provisional"
FINAL_AFTER = timedelta(minutes=2)
GIVE_UP_AFTER = timedelta(days=3)
SWEEP_EVERY_S = 300
TERMINAL = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}
APIFY_BILLED = ("apify", "fireround")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def read_final_usd(run_id: str) -> float | None:
    """Apify's billed total for a finished run; None while it runs or when unreadable."""
    token = get_settings().apify_api_token
    if not token:
        return None
    r = httpx.get(f"{APIFY_BASE}/actor-runs/{run_id}", params={"token": token}, timeout=30)
    if r.status_code != 200:
        return None
    run = (r.json() or {}).get("data") or {}
    if run.get("status") not in TERMINAL or run.get("usageTotalUsd") is None:
        return None
    return float(run["usageTotalUsd"])


def due(db: Session, now: datetime | None = None, limit: int = 200) -> list[ProviderAttempt]:
    """Provisional Apify attempts old enough for their final bill, oldest first."""
    now = now or datetime.now(timezone.utc)
    return (db.query(ProviderAttempt)
            .filter(ProviderAttempt.provider.in_(APIFY_BILLED), ProviderAttempt.cost_source == PROVISIONAL,
                    ProviderAttempt.provider_ref.isnot(None), ProviderAttempt.created_at <= now - FINAL_AFTER)
            .order_by(ProviderAttempt.created_at).limit(limit).all())


def settled_charge(db: Session, run: ApiRun, reservation: WalletReservation, final_micro: int) -> int:
    """What the run's charge becomes on this final cost (see the module docstring)."""
    from .executor import _charge_micro, _charge_raw, _max_cost_micro

    bps = pricing.workspace_markup_bps(db, run.organization_id)
    max_cost = _max_cost_micro(run.routing_opts or {})
    if run.capability is None:
        return _charge_raw(final_micro, None, reservation.amount_micro, max_cost, bps)
    return max(run.charged_micro or 0, _charge_micro(0, final_micro, reservation.amount_micro, max_cost, bps))


def apply_final(db: Session, attempt_id: str, final_micro: int, write: bool = True) -> dict | None:
    """Record one attempt's final cost and move its run's charge. Returns what
    changed, or None when another worker finalized it first. write=False
    computes the same row and leaves everything as it was."""
    att = db.query(ProviderAttempt).filter_by(id=attempt_id).with_for_update().one_or_none()
    if att is None or att.cost_source != PROVISIONAL:
        db.rollback()
        return None
    run = db.get(ApiRun, att.run_id)
    last = (db.query(ProviderAttempt.id).filter_by(run_id=run.id)
            .order_by(ProviderAttempt.created_at.desc()).first())
    reservation = (db.query(WalletReservation).filter_by(run_id=run.id, status="settled")
                   .order_by(WalletReservation.closed_at.desc()).first())
    old_cost, old_charge = att.cost_micro or 0, run.charged_micro or 0
    new_charge = old_charge
    if reservation is not None and old_charge and last is not None and last.id == att.id:
        new_charge = settled_charge(db, run, reservation, final_micro)
    row = {"attempt_id": att.id, "run_id": run.id, "organization_id": run.organization_id,
           "what": run.capability or f"raw: {run.endpoint}", "apify_run": att.provider_ref,
           "provisional_cost": old_cost, "final_cost": final_micro,
           "charged": old_charge, "charge_now": new_charge, "delta": new_charge - old_charge}
    if not write:
        db.rollback()
        return row
    att.cost_micro, att.cost_source = final_micro, "measured"
    run.provider_cost_micro = (run.provider_cost_micro or 0) - old_cost + final_micro
    delta = new_charge - old_charge
    if not delta:
        db.commit()
        return row
    run.charged_micro = new_charge
    reservation.settled_micro = new_charge
    if delta > 0:
        billing.debit(db, reservation.wallet_id, delta, "usage_charge", reference=run.id,
                      note="Apify final bill: rest of the charge")
    else:
        billing.credit(db, reservation.wallet_id, -delta, "usage_charge", reference=run.id,
                       note="Apify final bill: overcharge returned")
    return row


def _keep_provisional(db: Session, attempt_id: str) -> None:
    att = db.query(ProviderAttempt).filter_by(id=attempt_id).with_for_update().one_or_none()
    if att is not None and att.cost_source == PROVISIONAL:
        att.cost_source = "estimated"
        log.warning("Apify final bill unreadable after %s: attempt %s keeps its provisional cost",
                    GIVE_UP_AFTER, attempt_id)
    db.commit()


def finalize(db: Session, *, write: bool = True, now: datetime | None = None,
             read=read_final_usd, limit: int = 200) -> list[dict]:
    """One pass over the due attempts. A run Apify cannot report yet waits for
    the next pass; past GIVE_UP_AFTER its provisional cost stands."""
    now = now or datetime.now(timezone.utc)
    targets = [(a.id, a.provider_ref, _aware(a.created_at)) for a in due(db, now, limit)]
    db.rollback()
    rows = []
    for attempt_id, ref, created in targets:
        try:
            usd = read(ref)
        except httpx.HTTPError as e:
            log.warning("Apify run %s unreadable: %r", ref, e)
            usd = None
        if usd is None:
            if write and now - created > GIVE_UP_AFTER:
                _keep_provisional(db, attempt_id)
            continue
        row = apply_final(db, attempt_id, round(usd * 1_000_000), write=write)
        if row is not None:
            rows.append(row)
    return rows
