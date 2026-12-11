import re
from dataclasses import dataclass, field
from typing import Protocol

from ..errors import err


@dataclass
class Quote:
    price_micro: int
    currency: str = "USD"


@dataclass
class RawProviderResponse:
    status_code: int
    payload: dict
    duration_ms: int


@dataclass
class Outcome:
    kind: str
    billable: bool
    detail: str = ""


@dataclass
class Secret:
    """Opaque credential holder — never logged, never serialized."""
    _value: str = field(repr=False)

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(****)"


class ProviderAdapter(Protocol):
    provider_slug: str

    def supported_capabilities(self) -> list[str]: ...
    def validate_input(self, capability: str, payload: dict) -> dict: ...
    def quote(self, capability: str, payload: dict) -> Quote: ...
    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse: ...
    def classify(self, capability: str, response: RawProviderResponse) -> Outcome: ...
    def normalize(self, capability: str, response: RawProviderResponse) -> dict: ...


def parse_json(response) -> dict:
    """Body of an httpx response as a dict, never raising (raw text on failure)."""
    try:
        body = response.json() if response.content else {}
    except ValueError:
        return {"raw": response.text[:500]}
    return body if isinstance(body, dict) else {"raw": body}


_PATH_ID = re.compile(r"^[^\s/?#%\\]{1,200}$")


def path_id(value, field: str) -> str:
    """A caller-supplied provider id that is about to be spliced into a URL
    path. Returns it stripped, or raises invalid_request."""
    if value is not None and not isinstance(value, (str, int)):
        raise err("invalid_request", f"{field} must be a single id string.")
    s = str(value if value is not None else "").strip()
    if not s or set(s) == {"."} or not _PATH_ID.match(s):
        raise err("invalid_request", f"{field} is not a valid id: it must be one plain provider id with no / ? # or % characters.")
    return s
