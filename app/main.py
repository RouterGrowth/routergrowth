import contextvars
import json
import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from backloop import record_requests
from sqlalchemy.exc import IntegrityError, ProgrammingError
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import agent_feedback, api_reference, infra, ratelimit, whitelabel
from .api.loops import router as loops_router
from .api.team import router as team_router
from .api.privacy import router as privacy_router
from .api.v1 import router as v1_router
from .api.tables import router as tables_router
from .api.skills import router as skills_router
from .config import get_settings
from .db import Base, engine, ensure_columns, stamp_alembic_head_if_unversioned
from .errors import ApiError
from .mcp import router as mcp_router
from .key_connect import router as key_connect_router
from .oauth import router as oauth_router
from .social_auth import router as social_auth_router
from .password_auth import router as password_auth_router
from .web.routes import router as web_router


_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")


class JsonFormatter(logging.Formatter):
    """json.dumps instead of a format string: quotes in messages and
    multi-line tracebacks stay one parseable line each."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {"level": record.levelname, "logger": record.name,
                   "message": record.getMessage(), "request_id": _request_id_var.get()}
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = [handler]
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


_configure_logging()
log = logging.getLogger("routergrowth")
settings = get_settings()


_problems = settings.production_problems()
if _problems:
    raise RuntimeError("Refusing to start with unsafe production settings: " + "; ".join(_problems))
for _warning in settings.production_warnings():
    log.warning(_warning)

if settings.sentry_dsn:
    import sentry_sdk

    sentry_sdk.init(dsn=settings.sentry_dsn, environment=settings.app_env,
                    traces_sample_rate=0.0, send_default_pii=False)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    import anyio

    from . import worker

    async def linkedin_billing_loop() -> None:
        """Sweep connected-account rentals, running inbox warm-ups and AgentMail
        domains and inboxes on the always-on API machine.

        Both uvicorn workers run this loop. The row locks and charged-through
        clocks in ops.linkedin, ops.warmups and ops.agentmail make overlapping
        sweeps idempotent.
        """
        from .db import SessionLocal
        from . import plans, verification
        from .ops import agentmail, linkedin, warmups

        while True:
            def sweep() -> None:
                db = SessionLocal()
                try:
                    rows = linkedin.refresh_statuses(db)
                    if rows:
                        log.info("Connected-account status sweep changed %d account(s)", len(rows))
                except Exception:
                    log.exception("Connected-account status sweep failed")
                    db.rollback()
                try:
                    rows = linkedin.renew(db, apply=True, disconnect_unpaid=True)
                    if rows:
                        log.info("LinkedIn billing sweep processed %d due account(s)", len(rows))
                except Exception:
                    log.exception("LinkedIn billing sweep failed")
                    db.rollback()
                try:
                    rows = verification.expire_signup_credits(db)
                    if rows:
                        log.info("Signup credit sweep closed %d grant(s)", len(rows))
                except Exception:
                    log.exception("Signup credit sweep failed")
                    db.rollback()
                try:
                    rows = plans.expire_credits(db)
                    if rows:
                        log.info("Plan credit sweep closed %d period(s)", len(rows))
                except Exception:
                    log.exception("Plan credit sweep failed")
                    db.rollback()
                try:
                    rows = [r for r in warmups.hold_connected(db) if r["result"] != "waiting"]
                    if rows:
                        log.info("Connected-mailbox sweep settled %d connect link(s)", len(rows))
                except Exception:
                    log.exception("Connected-mailbox sweep failed")
                    db.rollback()
                try:
                    rows = warmups.renew(db, apply=True, pause_unpaid=True)
                    if rows:
                        log.info("Mailivery seat billing sweep processed %d due seat(s)", len(rows))
                except Exception:
                    log.exception("Warm-up billing sweep failed")
                    db.rollback()
                try:
                    rows = agentmail.renew(db, apply=True, release_unpaid=True)
                    if rows:
                        log.info("AgentMail billing sweep processed %d due domain(s) and inbox(es)", len(rows))
                except Exception:
                    log.exception("AgentMail billing sweep failed")
                finally:
                    db.close()

            await anyio.to_thread.run_sync(sweep)
            await anyio.sleep(60 * 60)

    async def apify_final_bill_loop() -> None:
        """Settle Apify runs on Apify's final bill a few minutes after they ran
        (app/apify_costs.py). Every worker runs it; the attempt row lock makes
        overlapping passes safe."""
        from . import apify_costs
        from .db import SessionLocal

        while True:
            await anyio.sleep(apify_costs.SWEEP_EVERY_S)

            def sweep() -> None:
                db = SessionLocal()
                try:
                    rows = apify_costs.finalize(db)
                    if rows:
                        log.info("Apify final bill: %d run(s) finalized, %d charge(s) adjusted",
                                 len(rows), sum(1 for r in rows if r["delta"]))
                except Exception:
                    log.exception("Apify final bill sweep failed")
                finally:
                    db.close()

            await anyio.to_thread.run_sync(sweep)

    async def webhook_delivery_loop() -> None:
        """Register this server's inbound URLs at the providers once, then
        retry due webhook deliveries (app/webhooks.py). Every worker runs it;
        the pending -> sending claim makes overlapping sweeps safe."""
        from . import events, webhooks
        from .db import SessionLocal

        def register() -> None:
            db = SessionLocal()
            try:
                for source in events.ensure_sources(db):
                    log.info("registered provider webhook %s", source)
            except Exception:
                log.exception("provider webhook registration failed")
            finally:
                db.close()

        await anyio.to_thread.run_sync(register)
        passes = 0
        while True:
            await anyio.sleep(webhooks.SWEEP_EVERY_S)
            passes += 1

            def sweep(prune: bool = passes % 120 == 0) -> None:
                db = SessionLocal()
                try:
                    webhooks.sweep(db)
                    if prune:
                        events.prune(db)
                except Exception:
                    log.exception("webhook delivery sweep failed")
                    db.rollback()
                finally:
                    db.close()

            await anyio.to_thread.run_sync(sweep)

    async def composio_actions_loop() -> None:
        """Keep each connected app's Composio actions listed as its raw
        endpoints (app/composio_actions.py): a sync a day, and right away for
        an app switched on with none yet. One worker at a time does it."""
        from . import composio_actions
        from .db import SessionLocal

        await anyio.sleep(90)
        while True:
            def sweep() -> None:
                db = SessionLocal()
                try:
                    out = composio_actions.sweep(db)
                    if out:
                        log.info("composio actions sync: %s", out)
                except Exception:
                    log.exception("composio actions sync failed")
                    db.rollback()
                finally:
                    db.close()

            await anyio.to_thread.run_sync(sweep)
            await anyio.sleep(composio_actions.SWEEP_EVERY_S)

    async def gtm_loops_loop() -> None:
        """Run the loops that are due (app/loops.py). Every worker runs it; a
        due loop goes to the worker whose update moved its next_run_at. A run
        can take minutes, so each pass does a few and the next pass follows."""
        from . import loops

        while True:
            await anyio.sleep(loops_every_s)
            try:
                await anyio.to_thread.run_sync(loops.sweep)
            except Exception:
                log.exception("loops sweep failed")

    loops_every_s = 30
    anyio.to_thread.current_default_thread_limiter().total_tokens = 128
    worker.start()
    worker.recover_on_startup()
    async with anyio.create_task_group() as tasks:
        if settings.app_env == "production":
            tasks.start_soon(linkedin_billing_loop)
            tasks.start_soon(apify_final_bill_loop)
            tasks.start_soon(webhook_delivery_loop)
            tasks.start_soon(gtm_loops_loop)
            tasks.start_soon(composio_actions_loop)
        yield
        tasks.cancel_scope.cancel()


app = FastAPI(
    title="RouterGrowth router",
    version="0.1.0",
    description="One API for every GTM signal and action.\n\n" + agent_feedback.INSTRUCTIONS,
    docs_url="/api-reference",
    openapi_url="/openapi.json",
    lifespan=_lifespan,
)
api_reference.install(app)

try:
    Base.metadata.create_all(bind=engine)
except (IntegrityError, ProgrammingError):
    logging.getLogger("routergrowth.db").info("schema bootstrapped by a sibling process")
for _added in ensure_columns():
    logging.getLogger("routergrowth.db").info("added column %s", _added)
    if _added == "loop_runs.mailed_at":
        from sqlalchemy import text as _sql
        with engine.begin() as _conn:
            _conn.execute(_sql("UPDATE loop_runs SET mailed_at = finished_at "
                               "WHERE mailed_at IS NULL AND finished_at IS NOT NULL"))
if stamp_alembic_head_if_unversioned():
    logging.getLogger("routergrowth.db").info("stamped alembic head on bootstrapped schema")


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}



_API_HOST_ALLOWED = ("/v1", "/mcp", "/oauth", "/feedback", "/.well-known", "/healthz",
                     "/api-reference", "/openapi.json")
_API_PATHS = ("/v1", "/mcp", "/oauth")


@app.middleware("http")
async def api_host_middleware(request: Request, call_next):
    host = request.headers.get("host", "").split(":")[0]
    if host == "api.routergrowth.com" and not request.url.path.startswith(_API_HOST_ALLOWED):
        return RedirectResponse(f"https://www.routergrowth.com{request.url.path}", status_code=308)
    return await call_next(request)


MEMORY_JUMP_MB = 50


@app.middleware("http")
async def memory_jump_middleware(request: Request, call_next):
    """Names the path when a process grows a lot during a request: the machines
    only show that memory went, not what took it. Requests overlap, so a line is
    a lead rather than proof."""
    before = infra.rss_mb()
    response = await call_next(request)
    after = infra.rss_mb()
    if before is not None and after is not None and after - before >= MEMORY_JUMP_MB:
        log.warning("memory_jump %s %s grew %d MB to %d MB", request.method, request.url.path, after - before, after)
    return response


@app.middleware("http")
async def forwarded_proto_middleware(request: Request, call_next):
    proto = request.headers.get("x-forwarded-proto")
    if proto:
        request.scope["scheme"] = proto
    return await call_next(request)


app.middleware("http")(ratelimit.middleware)


class BodySizeLimitMiddleware:
    """Refuse request bodies above the configured cap: by Content-Length up
    front, and by counting streamed chunks for bodies sent without one. No
    endpoint takes more than a few kilobytes of JSON, except the run paths
    (/v1/run, /mcp), which carry email.send attachments inline as base64 and
    get their own, larger cap; anything else is a mistake or an attempt to
    exhaust the 512 MB VM."""

    RUN_PATHS = ("/v1/run", "/mcp")

    def __init__(self, app, max_bytes: int, run_max_bytes: int | None = None):
        self.app, self.max_bytes = app, max_bytes
        self.run_max_bytes = max(max_bytes, run_max_bytes or max_bytes)

    def cap_for(self, path: str) -> int:
        return self.run_max_bytes if path.rstrip("/") in self.RUN_PATHS else self.max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cap = self.cap_for(scope.get("path") or "")
        declared = dict(scope.get("headers") or {}).get(b"content-length")
        if declared is not None and declared.isdigit() and int(declared) > cap:
            return await self._refuse(scope, send, cap)
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > cap:
                    raise ApiError("payload_too_large",
                                   f"Request body exceeds {cap} bytes.", 413)
            return message

        return await self.app(scope, limited_receive, send)

    async def _refuse(self, scope, send, cap: int):
        exc = ApiError("payload_too_large", f"Request body exceeds {cap} bytes.", 413)
        exc.request_id = (scope.get("state") or {}).get("request_id", exc.request_id)
        body = json.dumps(exc.to_payload()).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_body_bytes,
                   run_max_bytes=settings.max_run_body_bytes)


def _security_headers(request: Request, headers) -> None:
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("X-Frame-Options", "DENY")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    if request.headers.get("x-forwarded-proto", request.url.scheme) == "https":
        headers.setdefault("Strict-Transport-Security", "max-age=63072000; includeSubDomains")
    if request.url.path.startswith(_API_PATHS):
        headers.setdefault("Cache-Control", "no-store")


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    _security_headers(request, response.headers)
    if response.status_code >= 400 and request.url.path.startswith(_API_PATHS):
        response.headers.setdefault("Link", agent_feedback.LINK_HEADER)
    return response


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    request.state.request_id = f"req_{uuid.uuid4().hex}"
    token = _request_id_var.set(request.state.request_id)
    try:
        response = await call_next(request)
    finally:
        _request_id_var.reset(token)
    response.headers["X-Request-Id"] = request.state.request_id
    return response


_origins = ["https://www.routergrowth.com", "https://routergrowth.com"]
if settings.app_env != "production":
    _origins += ["http://localhost:8899", "http://localhost:8000", "http://127.0.0.1:8899"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["authorization", "content-type", "idempotency-key", "mcp-protocol-version",
                   "payment-signature"],
    expose_headers=["X-Request-Id", "Idempotent-Replay", "WWW-Authenticate", "Retry-After",
                    "PAYMENT-REQUIRED", "PAYMENT-RESPONSE"],
)



def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or f"req_{uuid.uuid4().hex}"


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    exc.request_id = _request_id(request)
    payload = exc.to_payload()
    if getattr(request.state, "whitelabel", False):
        payload = whitelabel.scrub(payload)
    return JSONResponse(status_code=exc.status_code, content=payload)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    errors = [{"field": ".".join(str(p) for p in e.get("loc", []) if p != "body" and not isinstance(p, int)) or "body",
               "message": e.get("msg", "invalid")} for e in exc.errors()]
    first = errors[0] if errors else {"field": "body", "message": "invalid"}
    out = ApiError("invalid_request", f"Invalid request: {first['field']}: {first['message']}.",
                   400, {"errors": errors})
    out.request_id = _request_id(request)
    return JSONResponse(status_code=400, content=out.to_payload())


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    if not request.url.path.startswith(_API_PATHS):
        return await http_exception_handler(request, exc)
    code = {404: "not_found", 405: "method_not_allowed", 401: "invalid_api_key", 403: "forbidden"}.get(
        exc.status_code, "invalid_request" if exc.status_code < 500 else "internal_error")
    out = ApiError(code, str(exc.detail) if exc.detail else "Request failed.", exc.status_code)
    out.request_id = _request_id(request)
    return JSONResponse(status_code=exc.status_code, content=out.to_payload(), headers=exc.headers)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    log.exception("unhandled error method=%s path=%s", request.method, request.url.path)
    out = ApiError("internal_error",
                   "Something failed on our side. Nothing was charged without settlement; retry, and "
                   "if it persists report it with POST /feedback (type bug, this request_id) or "
                   "write to hello@routergrowth.com.", 500)
    out.request_id = _request_id(request)
    response = JSONResponse(status_code=500, content=out.to_payload(),
                            headers={"X-Request-Id": out.request_id, "Link": agent_feedback.LINK_HEADER})
    _security_headers(request, response.headers)
    return response


app.include_router(v1_router)
app.include_router(tables_router)
app.include_router(skills_router)
app.include_router(social_auth_router)
app.include_router(password_auth_router)
app.include_router(loops_router)
app.include_router(team_router)
app.include_router(privacy_router)
app.include_router(agent_feedback.router)
app.include_router(mcp_router)
app.include_router(oauth_router)
app.include_router(key_connect_router)
app.include_router(web_router)
app.mount("/static", StaticFiles(directory=__file__.rsplit("/", 1)[0] + "/web/static"), name="static")

app.add_middleware(record_requests, url=settings.backloop_url or None,
                   ingest_key=settings.backloop_ingest_key or None, service=agent_feedback.SERVICE)
