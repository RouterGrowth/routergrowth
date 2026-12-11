"""In-process run worker."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from .db import SessionLocal
from .errors import ApiError
from .models import ApiRun

log = logging.getLogger("routergrowth.worker")

MAX_WORKERS = 16
TERMINAL = {"succeeded", "no_match", "failed", "timed_out", "cancelled", "blocked"}
EVENT_TTL_S = 900

INTERRUPTED_AFTER_S = 900

_pool: ThreadPoolExecutor | None = None
_events: dict[str, threading.Event] = {}
_created: dict[str, float] = {}
_errors: dict[str, ApiError] = {}
_lock = threading.Lock()


def start() -> None:
    global _pool
    if _pool is None:
        _pool = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="run")


def release_holds(db, run_id: str) -> int:
    """Release every hold still open on a run that will never settle. The
    executor releases on the paths it controls; this covers a crash between
    reserve and settle, and runs interrupted by a restart."""
    from . import billing
    from .models import WalletReservation

    n = 0
    for res in db.query(WalletReservation).filter_by(run_id=run_id, status="held").all():
        billing.release(db, res.id)
        n += 1
    if n:
        log.info("released %d orphaned hold(s) on run %s", n, run_id)
    return n


def _job(run_id: str) -> None:
    from .executor import run_existing
    db = SessionLocal()
    try:
        claimed = db.query(ApiRun).filter(ApiRun.id == run_id, ApiRun.status == "queued").update(
            {"status": "running"}, synchronize_session=False)
        db.commit()
        if claimed != 1:
            return
        run = db.get(ApiRun, run_id)
        try:
            run_existing(db, run)
        except ApiError as e:
            db.rollback()
            run = db.get(ApiRun, run_id)
            if run.status not in TERMINAL:
                run.status = "failed"
            if not run.error_code:
                run.error_code, run.error_message = e.code, e.message
            run.finished_at = run.finished_at or datetime.now(timezone.utc)
            db.commit()
            release_holds(db, run_id)
            with _lock:
                _errors[run_id] = e
        except Exception as e:
            log.exception("run %s crashed", run_id)
            db.rollback()
            run = db.get(ApiRun, run_id)
            if run.status not in TERMINAL:
                run.status, run.error_code = "failed", "internal_error"
                run.error_message = "The run crashed inside the router. You were not charged."
                run.finished_at = datetime.now(timezone.utc)
                db.commit()
            release_holds(db, run_id)
    finally:
        db.close()
        ev = _events.get(run_id)
        if ev:
            ev.set()


def _prune_locked(now: float) -> None:
    stale = [rid for rid, t in _created.items()
             if now - t > EVENT_TTL_S and (rid not in _events or _events[rid].is_set())]
    for rid in stale:
        _events.pop(rid, None)
        _created.pop(rid, None)
        _errors.pop(rid, None)


def submit(run_id: str) -> None:
    start()
    now = time.monotonic()
    with _lock:
        if len(_events) > 512:
            _prune_locked(now)
        _events[run_id] = threading.Event()
        _created[run_id] = now
    _pool.submit(_job, run_id)


def wait(run_id: str, timeout_s: float, is_done) -> bool:
    """Block up to timeout_s for the run to finish. is_done() re-reads the
    database, which covers runs executed by a previous process."""
    ev = _events.get(run_id)
    if ev is None:
        deadline = timeout_s
        step = 0.25
        while deadline > 0:
            if is_done():
                return True
            threading.Event().wait(min(step, deadline))
            deadline -= step
        return is_done()
    return ev.wait(timeout_s) or is_done()


def take_error(run_id: str) -> ApiError | None:
    with _lock:
        return _errors.pop(run_id, None)


def forget(run_id: str) -> None:
    with _lock:
        _events.pop(run_id, None)
        _created.pop(run_id, None)
        _errors.pop(run_id, None)


def recover_on_startup(min_age_s: float = INTERRUPTED_AFTER_S, recheck: bool = True) -> dict:
    """Resubmit queued runs, fail runs that were mid-flight when their process
    died. Runs younger than min_age_s may be alive elsewhere and are left
    alone; with recheck, one later pass fails the ones that were not."""
    db = SessionLocal()
    requeued, failed, released = 0, 0, 0
    try:
        in_flight = db.query(ApiRun).filter(ApiRun.status.in_(["running", "reserved", "created"]))
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=min_age_s)
        interrupted = in_flight.filter(ApiRun.created_at <= cutoff).all()
        if recheck and min_age_s > 0 and in_flight.filter(ApiRun.created_at > cutoff).count():
            timer = threading.Timer(min_age_s + 30, recover_on_startup, kwargs={"min_age_s": min_age_s, "recheck": False})
            timer.daemon = True
            timer.start()
        for run in interrupted:
            run.status, run.error_code = "failed", "interrupted"
            run.error_message = "The router restarted while this run was executing. Any hold was released; retry the run."
            run.finished_at = datetime.now(timezone.utc)
            failed += 1
        db.commit()
        for run in interrupted:
            released += release_holds(db, run.id)
        queued = [r.id for r in db.query(ApiRun).filter(ApiRun.status == "queued").all()]
    finally:
        db.close()
    for rid in queued:
        submit(rid)
        requeued += 1
    if failed or requeued:
        log.info("worker recovery: requeued=%d failed=%d holds_released=%d", requeued, failed, released)
    return {"requeued": requeued, "failed": failed, "holds_released": released}
