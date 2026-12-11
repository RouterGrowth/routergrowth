"""The work apps connected through Composio (2026-12-03): what Slack, Microsoft Teams, Jira,
Salesforce and LinkedIn Ads share on top of the connection lifecycle (app/adapters/connected.py).
Not an adapter and not in LIVE_ADAPTERS."""

import time

import httpx

from ..errors import err
from . import composio
from .base import Outcome, Quote, RawProviderResponse, Secret
from .connected import REVOKED, Connected


def data(body: dict) -> dict:
    """The app's own JSON, out of the proxy's envelope."""
    inner = body.get("data")
    return inner if isinstance(inner, dict) else {}


def items(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def limit(payload: dict, default: int, most: int, field: str = "limit") -> int:
    value = payload.get(field, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= most:
        raise err("invalid_request", f"{field} must be a whole number from 1 to {most}.")
    return value


def text(payload: dict, field: str, most: int, required: bool = False) -> str:
    value = payload.get(field)
    if value is None or value == "":
        if required:
            raise err("invalid_request", f"{field} is required.")
        return ""
    if not isinstance(value, str):
        raise err("invalid_request", f"{field} must be a string.")
    value = value.strip()
    if required and not value:
        raise err("invalid_request", f"{field} is required.")
    if len(value) > most:
        raise err("invalid_request", f"{field} holds {len(value)} characters; the most is {most}.")
    return value


class ConnectedApp(Connected):
    ENDPOINTS: dict[str, list[str]] = {}
    WHAT = "this account"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(self.ENDPOINTS)

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in self.ENDPOINTS:
            raise err("provider_not_available", f"{self.provider_slug} does not serve {capability}.")
        if self.is_connection(capability):
            return self.validate_connection(capability, payload)
        self._org()
        out = self.bound(payload)
        return {**self.validate_data(capability, payload), **out}

    def validate_data(self, capability: str, payload: dict) -> dict:
        return {}

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=0)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if self.is_connection(capability):
                code, body = self.execute_connection(capability, payload)
            else:
                row, refusal = self._active(payload)
                code, body = refusal if refusal else self.run_data(capability, row, payload)
        except httpx.TimeoutException:
            code, body = 408, {"error": "composio timed out"}
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        raise NotImplementedError

    def unwrap(self, code: int, out: dict) -> tuple[int, dict]:
        """The app's real status, for an app that answers errors with a 200 (Slack)."""
        return code, out

    def call(self, row: dict, method: str, url: str, body: dict | list | None = None, query: dict | None = None,
             headers: dict | None = None) -> tuple[int, dict]:
        """One request to the app as this connection."""
        meta = dict(row.get("meta") or {})
        code, out = composio.proxy(str(row["external_id"]), self._user(row["name"], meta), method, url,
                                   body=body, query=query, headers=headers)
        if out.get("_layer") == "provider":
            code, out = self.unwrap(code, out)
        if code == 401 and out.get("_layer") == "provider":
            self._resources().put(self.KIND, row["name"], str(row["external_id"]), {**meta, "status": REVOKED})
        return code, {**out, "_name": row["name"]}

    @staticmethod
    def guard(row: dict, message: str, code: int = 409, **extra) -> tuple[int, dict]:
        """A refusal decided here, before anything was written."""
        return code, {"_layer": "guard", "_name": row["name"], "error": message, **extra}

    def detail(self, body: dict) -> str:
        """The app's error as one line. Adapters whose app words it differently override this."""
        inner = data(body)
        error = inner.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error.get("code") or "").strip()[:500]
        for key in ("message", "error_description", "error", "raw"):
            if inner.get(key):
                return str(inner[key]).strip()[:500]
        return ""

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        decided = self.classify_connection(capability, response)
        if decided:
            return decided
        body, code = response.payload, response.status_code
        if body.get("_layer") == "guard":
            return Outcome("provider_error", billable=False, detail=str(body.get("error") or "refused"))
        if code >= 400:
            return self.refused(code, body)
        return self.classify_data(capability, body)

    def classify_data(self, capability: str, body: dict) -> Outcome:
        return Outcome("succeeded", billable=True)

    def refused(self, code: int, body: dict) -> Outcome:
        name, said = body.get("_name") or "main", self.detail(body)
        if code == 429:
            return Outcome("provider_rate_limited", billable=False,
                           detail=f"{self.APP}'s rate limit: {said or 'too many requests'}. Wait and send it again.")
        if code == 401:
            return Outcome("provider_error", billable=False,
                           detail=f"{self.APP} refused the connection \"{name}\": the access was removed or lapsed. Run "
                                  f"{self.NS}.account with name \"{name}\" to reconnect.")
        if code == 403:
            return Outcome("provider_error", billable=False,
                           detail=f"{self.APP} refused: {said or 'missing permission'}. The account behind \"{name}\" "
                                  f"needs access to {self.WHAT}.")
        if code == 404:
            return Outcome("provider_error", billable=False,
                           detail=f"{self.APP} does not know {self.WHAT} for the connection \"{name}\": {said or 'not found'}.")
        if code in (400, 409, 422):
            return Outcome("provider_error", billable=False, detail=f"{self.APP} refused the request: {said or 'invalid input'}.")
        return Outcome("provider_error", billable=False, detail=f"{self.APP} HTTP {code}: {said or 'no detail'}")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        return 0, "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if self.is_connection(capability):
            return self.normalize_connection(capability, b)
        return self.normalize_data(capability, b)

    def normalize_data(self, capability: str, body: dict) -> dict:
        return {"account": body.get("_name") or ""}
