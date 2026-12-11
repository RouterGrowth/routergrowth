"""Live TinyFish adapter (2026-10-08): a browser agent for the sites that
have no API. It opens a real browser on a URL, works toward a goal stated in
plain language, and returns what it extracted.

  web.agent → POST https://agent.tinyfish.ai/v1/automation/run-async
              then poll GET /v1/runs/{id}   (cancel: POST /v1/runs/{id}/cancel)"""

import time

import httpx

from ..config import get_settings
from ..errors import err
from ..pricing import per_result
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json, path_id

API_BASE = "https://agent.tinyfish.ai"
STEP_USD = 0.0
DEFAULT_MAX_STEPS = 20
MAX_STEPS = 100
GOAL_CHARS = 2000
POLL_S = 3
RUN_MAX_DURATION_S = 600
MAX_WAIT_S = 690
TERMINAL = ("COMPLETED", "FAILED", "CANCELLED")
ACTIONS_KEPT = 100

ENDPOINTS: dict[str, list[str]] = {"web.agent": ["/v1/automation/run-async", "/v1/runs/{id}"]}
LIMITS: dict[str, int] = {"web.agent": DEFAULT_MAX_STEPS}
VERIFIED: set[str] = set()
STEP_PRICE_MICRO = per_result(STEP_USD)
PRICING: dict[str, dict[str, int]] = {"web.agent": {"base": 0, "per_result": STEP_PRICE_MICRO}}


def _max_steps(p: dict) -> int:
    return max(1, min(int(p.get("max_steps") or DEFAULT_MAX_STEPS), MAX_STEPS))


def _body(p: dict) -> dict:
    body = {"url": str(p["url"]).strip(), "goal": str(p["goal"]).strip()[:GOAL_CHARS],
            "api_integration": "routergrowth",
            "agent_config": {"max_steps": _max_steps(p), "max_duration_seconds": RUN_MAX_DURATION_S}}
    if p.get("output_schema"):
        body["output_schema"] = p["output_schema"]
    return body


def steps_taken(body: dict) -> int | None:
    """Steps TinyFish counted for the run, from num_of_steps or the step list."""
    n = body.get("num_of_steps")
    if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
        return n
    steps = body.get("steps")
    return len(steps) if isinstance(steps, list) and steps else None


def _error(body: dict) -> dict:
    e = body.get("error")
    return e if isinstance(e, dict) else {}


class TinyFishAdapter:
    provider_slug = "tinyfish"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"tinyfish does not serve {capability}.")
        url = payload.get("url")
        if not url or not str(url).strip().startswith(("http://", "https://")):
            raise err("invalid_request", "url is required and must be a public absolute URL.")
        if not str(payload.get("goal") or "").strip():
            raise err("invalid_request", "goal is required: say in one or two sentences what to do on the page and what to return.")
        steps = payload.get("max_steps")
        if steps is not None and (isinstance(steps, bool) or not isinstance(steps, int) or not 1 <= steps <= MAX_STEPS):
            raise err("invalid_request", f"max_steps must be an integer from 1 to {MAX_STEPS}.")
        schema = payload.get("output_schema")
        if schema is not None and not isinstance(schema, dict):
            raise err("invalid_request", "output_schema must be a JSON Schema object.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=STEP_PRICE_MICRO * _max_steps(payload))

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """The steps the run took, at the per-step price: a run that ends in 6
        steps is charged 6, whatever max_steps reserved."""
        steps = steps_taken(response.payload)
        return None if steps is None else STEP_PRICE_MICRO * min(steps, _max_steps(payload))

    def _headers(self) -> dict:
        return {"X-API-Key": get_settings().tinyfish_api_key, "Content-Type": "application/json"}

    def _run(self, run_id: str) -> httpx.Response:
        return httpx.get(f"{API_BASE}/v1/runs/{run_id}", params={"screenshots": "none", "html": "none"},
                         headers=self._headers(), timeout=30)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()

        def elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            submit = httpx.post(f"{API_BASE}/v1/automation/run-async", json=_body(payload),
                                headers=self._headers(), timeout=60)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": {"message": "tinyfish timed out"}}, elapsed())
        body = parse_json(submit)
        if submit.status_code >= 400 or not body.get("run_id"):
            return RawProviderResponse(submit.status_code if submit.status_code >= 400 else 502, body, elapsed())
        run_id = path_id(body["run_id"], "run_id")
        deadline = started + MAX_WAIT_S
        last: dict = {}
        while time.monotonic() < deadline:
            time.sleep(POLL_S)
            try:
                poll = self._run(run_id)
            except httpx.HTTPError:
                continue
            if poll.status_code >= 500 or poll.status_code == 429:
                continue
            last = parse_json(poll)
            if poll.status_code >= 400:
                return RawProviderResponse(poll.status_code, {**last, "_run_id": run_id}, elapsed())
            if last.get("status") in TERMINAL:
                return RawProviderResponse(200, {**last, "_run_id": run_id}, elapsed())
        try:
            httpx.post(f"{API_BASE}/v1/runs/{run_id}/cancel", headers=self._headers(), timeout=15)
            last = parse_json(self._run(run_id)) or last
        except httpx.HTTPError:
            pass
        return RawProviderResponse(408, {**last, "_run_id": run_id, "_timed_out": True}, elapsed())

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        body, code = response.payload, response.status_code
        e = _error(body)
        detail = str(e.get("message") or body.get("message") or "")[:200]
        if code == 408:
            return Outcome("provider_timeout", billable=False,
                           detail="the agent did not finish in time and was stopped. Lower max_steps or narrow the goal.")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="tinyfish rate limit")
        if code == 401:
            return Outcome("provider_error", billable=False, detail="tinyfish rejected the platform credentials")
        if code in (402, 403):
            return Outcome("provider_error", billable=False, detail="tinyfish platform wallet exhausted or forbidden")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"tinyfish HTTP {code}: {detail}")
        status = body.get("status")
        if status == "COMPLETED":
            if body.get("result") not in (None, {}, [], ""):
                return Outcome("succeeded", billable=True)
            return Outcome("succeeded" if steps_taken(body) else "no_match", billable=bool(steps_taken(body)),
                           detail="the agent finished without extracting anything")
        if status == "FAILED" and e.get("category") == "AGENT_FAILURE" and steps_taken(body):
            return Outcome("succeeded", billable=True, detail=detail)
        if status == "FAILED" and e.get("category") == "AGENT_FAILURE":
            return Outcome("no_match", billable=False, detail=detail or "the agent could not start on this page")
        return Outcome("provider_error", billable=False,
                       detail=detail or f"tinyfish run ended {str(status or 'without a status').lower()}")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        if response.status_code >= 400 and not response.payload.get("_timed_out"):
            return 0, "estimated"
        steps = steps_taken(response.payload)
        if steps is None:
            return None, None
        return round(STEP_USD * steps * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        e = _error(b)
        done = b.get("status") == "COMPLETED"
        actions = [str(s.get("action")) for s in (b.get("steps") or []) if isinstance(s, dict) and s.get("action")]
        out = {"run_id": b.get("_run_id") or b.get("run_id") or "",
               "status": "completed" if done else "goal_not_reached",
               "result": b.get("result"), "steps": steps_taken(b) or 0,
               "actions": actions[:ACTIONS_KEPT],
               "started_at": b.get("started_at"), "finished_at": b.get("finished_at")}
        if not done:
            out["error"] = {"code": e.get("code") or "", "message": str(e.get("message") or "")[:500]}
            out["note"] = ("The agent took these steps and could not reach the goal; the steps are billed. "
                           "Read actions for where it stopped, then narrow the goal or start from a deeper URL.")
        return out
