"""Per-client rate limits: in-process token buckets keyed by client IP, or by
bearer credential on the routes agents call."""

import hashlib
import math
import threading
import time
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse

from .config import get_settings
from .errors import ApiError


@dataclass(frozen=True)
class Rule:
    name: str
    methods: tuple[str, ...]
    prefix: str
    limits: tuple[tuple[int, float], ...]
    per_credential: bool = False
    ip_backstop: tuple[tuple[int, float], ...] = ()


RULES: tuple[Rule, ...] = (
    Rule("password-links", ("POST",), "/v1/auth/password/request-link", ((5, 60), (30, 3600))),
    Rule("password-signup", ("POST",), "/v1/auth/password/signup", ((5, 60), (20, 3600))),
    Rule("password-complete", ("POST",), "/v1/auth/password/complete", ((10, 60), (60, 3600))),
    Rule("social-login", (), "/v1/auth/social", ((30, 60), (120, 3600))),
    Rule("password-signin", ("POST",), "/v1/auth/sign-in", ((10, 60), (60, 3600))),
    Rule("request-code", ("POST",), "/v1/auth/request-code", ((5, 60), (30, 3600))),
    Rule("verify-code", ("POST",), "/v1/auth/verify-code", ((10, 60), (60, 3600))),
    Rule("set-password", ("POST",), "/v1/auth/set-password", ((10, 60),)),
    Rule("auth", (), "/v1/auth", ((600, 60),)),
    Rule("oauth-register", ("POST",), "/oauth/register", ((20, 60), (200, 3600))),
    Rule("oauth-token", ("POST",), "/oauth/token", ((300, 60),)),
    Rule("oauth-consent", ("POST",), "/oauth/consent", ((20, 60),)),
    Rule("lead-finder-submit", ("POST",), "/v1/tools/lead-finder/requests", ((3, 60), (10, 3600))),
    Rule("lead-finder-confirm", ("POST",), "/v1/tools/lead-finder/confirm", ((10, 60),)),
    Rule("lead-finder-status", ("POST",), "/v1/tools/lead-finder/status", ((60, 60),)),
    Rule("app-request", ("POST",), "/v1/apps/requests", ((3, 60), (15, 3600)), per_credential=True,
         ip_backstop=((60, 60),)),
    Rule("ask", ("POST",), "/v1/ask", ((8, 60), (40, 3600))),
    Rule("opt-out-confirm", ("POST",), "/v1/privacy/opt-out/confirm", ((10, 60),)),
    Rule("opt-out-preview", ("POST",), "/v1/privacy/opt-out/preview", ((30, 60),)),
    Rule("opt-out-submit", ("POST",), "/v1/privacy/opt-out", ((3, 60), (10, 3600))),
    Rule("feedback", ("POST",), "/feedback", ((30, 60), (300, 3600))),
    Rule("discover", (), "/v1/discover", ((60, 60),), per_credential=True, ip_backstop=((600, 60),)),
    Rule("catalog", (), "/v1/catalog", ((120, 60),), per_credential=True, ip_backstop=((1200, 60),)),
    Rule("inspect", (), "/v1/inspect", ((120, 60),), per_credential=True, ip_backstop=((1200, 60),)),
    Rule("mcp", ("POST",), "/mcp", ((300, 60),), per_credential=True, ip_backstop=((3000, 60),)),
    Rule("inbound", ("POST",), "/v1/inbound", ((6000, 60),)),
    Rule("api", (), "/v1", ((600, 60),), per_credential=True, ip_backstop=((6000, 60),)),
)

SIGNUP_SCOPE = "signup"
SIGNUP_WINDOW_S = 86_400.0


class Limiter:
    """Token buckets in memory. allow() returns None when the request may
    proceed, or the number of seconds until one token is available."""

    def __init__(self, max_entries: int = 50_000):
        self._buckets: dict[tuple[str, str, float], tuple[float, float]] = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def allow(self, scope: str, key: str, limits: tuple[tuple[int, float], ...],
              now: float | None = None) -> float | None:
        now = time.monotonic() if now is None else now
        with self._lock:
            refilled: list[tuple[tuple[str, str, float], float, int, float]] = []
            retry = 0.0
            for limit, window in limits:
                bucket_key = (scope, key, window)
                tokens, stamp = self._buckets.get(bucket_key, (float(limit), now))
                tokens = min(float(limit), tokens + (now - stamp) * limit / window)
                if tokens < 1.0:
                    retry = max(retry, (1.0 - tokens) * window / limit)
                refilled.append((bucket_key, tokens, limit, window))
            if retry > 0:
                for bucket_key, tokens, _, _ in refilled:
                    self._buckets[bucket_key] = (tokens, now)
                return retry
            for bucket_key, tokens, _, _ in refilled:
                self._buckets[bucket_key] = (tokens - 1.0, now)
            if len(self._buckets) > self._max_entries:
                self._prune_locked(now)
            return None

    def _prune_locked(self, now: float) -> None:
        for bucket_key in [k for k, (_, stamp) in self._buckets.items() if now - stamp > k[2]]:
            del self._buckets[bucket_key]

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


limiter = Limiter()


def match(method: str, path: str) -> Rule | None:
    for rule in RULES:
        if rule.methods and method not in rule.methods:
            continue
        if path == rule.prefix or path.startswith(rule.prefix.rstrip("/") + "/") or path.startswith(rule.prefix):
            return rule
    return None


def client_ip(request: Request) -> str:
    """Fly sets Fly-Client-IP on every proxied request and overwrites any
    client-supplied value; locally there is no proxy and the socket peer is
    the client."""
    return (request.headers.get("fly-client-ip")
            or (request.client.host if request.client else "unknown"))


def credential_key(request: Request) -> str | None:
    """A non-reversible id for the bearer credential on this request (the
    Authorization header, or the key in a /mcp/k/{key} connector URL), or
    None when there is none. Nothing is validated here: a made-up key gets
    its own bucket, which the rule's IP backstop bounds."""
    raw = ""
    if request.url.path.startswith("/mcp/k/"):
        raw = request.url.path[len("/mcp/k/"):].split("/", 1)[0]
    else:
        header = request.headers.get("authorization", "")
        if header[:7].lower() == "bearer ":
            raw = header[7:].strip()
    return "cred:" + hashlib.sha256(raw.encode()).hexdigest()[:32] if raw else None


def _refused(request: Request, retry_after: float, message: str) -> JSONResponse:
    exc = ApiError("rate_limited", message, 429, {"retry_after_seconds": math.ceil(retry_after)})
    exc.request_id = getattr(request.state, "request_id", exc.request_id)
    return JSONResponse(status_code=429, content=exc.to_payload(),
                        headers={"Retry-After": str(math.ceil(retry_after))})


async def middleware(request: Request, call_next):
    if not get_settings().rate_limits_enabled:
        return await call_next(request)
    rule = match(request.method, request.url.path)
    if rule is not None:
        ip = client_ip(request)
        credential = credential_key(request) if rule.per_credential else None
        retry = limiter.allow(rule.name, credential or ip, rule.limits)
        if retry is None and credential and rule.ip_backstop:
            retry = limiter.allow(rule.name + ":ip", ip, rule.ip_backstop)
        if retry is not None:
            return _refused(request, retry,
                            f"Too many requests from this client for {rule.prefix}; "
                            f"retry in {math.ceil(retry)} seconds.")
    return await call_next(request)


def check_signup(request: Request) -> None:
    """Raise rate_limited when this client IP has created its daily quota of
    workspaces. Called only on the path that creates one."""
    settings = get_settings()
    if not settings.rate_limits_enabled:
        return
    retry = limiter.allow(SIGNUP_SCOPE, client_ip(request), ((settings.signups_per_ip_per_day, SIGNUP_WINDOW_S),))
    if retry is not None:
        raise ApiError("rate_limited",
                       "This network has created its daily quota of new workspaces. Sign in to an "
                       "existing one, or write to hello@routergrowth.com if you need more.",
                       429, {"retry_after_seconds": math.ceil(retry)})
