"""France Travail Offres d'emploi v2: the French public job board, raw endpoints only."""

import threading
import time

import httpx

from ..config import get_settings
from ..errors import err

TOKEN_URL = "https://entreprise.francetravail.fr/connexion/oauth2/access_token"
SCOPE = "api_offresdemploiv2 o2dsoffre"
ENDPOINTS: dict[str, list[str]] = {}
PRICING: dict[str, dict] = {}
VERIFIED: set[str] = set()

_lock = threading.Lock()
_token: dict = {"value": None, "expires_at": 0.0}


def send(method: str, url: str, **kw) -> httpx.Response:
    """Token HTTP goes through here so tests can replace it."""
    return httpx.request(method, url, **kw)


def credentialed(s) -> bool:
    return bool(s.france_travail_client_id and s.france_travail_client_secret)


def access_token() -> str:
    """A valid bearer token, fetched with the client credentials grant and cached."""
    s = get_settings()
    if not credentialed(s):
        raise err("provider_not_available", "France Travail credentials are not configured.")
    with _lock:
        if _token["value"] and time.monotonic() < _token["expires_at"]:
            return _token["value"]
        r = send("POST", TOKEN_URL, params={"realm": "/partenaire"},
                 data={"grant_type": "client_credentials", "client_id": s.france_travail_client_id,
                       "client_secret": s.france_travail_client_secret, "scope": SCOPE},
                 headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
        try:
            body = r.json()
        except ValueError:
            body = {}
        token = body.get("access_token") if isinstance(body, dict) else None
        if r.status_code >= 400 or not token:
            raise err("provider_error", f"France Travail token request failed (HTTP {r.status_code}).")
        _token["value"] = token
        _token["expires_at"] = time.monotonic() + max(int(body.get("expires_in") or 0) - 60, 30)
        return token


def reset_token() -> None:
    with _lock:
        _token.update(value=None, expires_at=0.0)


class FranceTravailAdapter:
    """Placeholder: no routed capability is served by France Travail yet."""

    provider_slug = "francetravail"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return []
