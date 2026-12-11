"""Apps a workspace connects with its own API key (2026-12-08): what such adapters share.
Not an adapter and not in LIVE_ADAPTERS; app/adapters/inboxkit.py is the first one built on it."""

import base64
import hashlib
import hmac
import secrets
import time

import httpx

from ..config import get_settings
from ..errors import err
from ..keyvault import VaultError, configured
from .base import Outcome, RawProviderResponse, Secret, parse_json
from .connected import DISCONNECTED, REVOKED, now
from .connected_app import ConnectedApp

LINK_TTL_S = 900
MAX_ATTEMPTS = 8
TIMEOUT_S = 30


class Bearer(httpx.Auth):
    """Puts the key on the request as it leaves. The caller's frames hold this object, not
    the key, so a stack trace through them shows nothing; httpx masks the Authorization
    header in its own reprs."""

    def __init__(self, secret: Secret, header: str = "Authorization", prefix: str = "Bearer "):
        self._secret, self._header, self._prefix = secret, header, prefix

    def auth_flow(self, request):
        request.headers[self._header] = self._prefix + self._secret.reveal()
        yield request


def send(method: str, url: str, **kw) -> httpx.Response:
    """The one place a keyed app is called from (tests replace it). No redirects: a key
    is never carried to a host other than the one the adapter names."""
    return httpx.request(method, url, timeout=kw.pop("timeout", TIMEOUT_S), follow_redirects=False, **kw)


def _sig(body: str) -> str:
    key = hmac.new(get_settings().api_key_hash_secret.encode(), b"key-connect", hashlib.sha256).digest()
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()[:40]


def link_token(organization_id: str, provider: str, name: str, connection_id: str, at: float | None = None) -> str:
    body = f"{organization_id}:{provider}:{name}:{connection_id}:{int((at or time.time()) + LINK_TTL_S)}"
    return base64.urlsafe_b64encode(body.encode()).decode().rstrip("=") + "." + _sig(body)


def read_token(token: str, at: float | None = None) -> dict | None:
    """The link's {organization_id, provider, name, connection_id}, or None when forged,
    malformed or expired."""
    try:
        raw, sig = token.rsplit(".", 1)
        body = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
        org, provider, name, connection_id, exp = body.split(":")
        expires = int(exp)
    except (ValueError, UnicodeDecodeError):
        return None
    if not hmac.compare_digest(sig, _sig(body)) or expires < (at or time.time()):
        return None
    return {"organization_id": org, "provider": provider, "name": name, "connection_id": connection_id}


def link_url(token: str) -> str:
    return f"{get_settings().public_api_url.rstrip('/')}/connect/key/{token}"


def link_is_fresh(meta: dict) -> bool:
    try:
        return 0 <= time.time() - float(meta.get("link_made") or 0) < LINK_TTL_S - 30
    except (TypeError, ValueError):
        return False


class KeyedApp(ConnectedApp):
    KEY_WHERE = ""
    KEY_NOTE = ""
    KEY_DOES = "read"
    IDENTITY: tuple[str, ...] = ("team", "key_hint")
    HOLDER = "the account's owner"
    TOOLKIT = ""

    @staticmethod
    def base_url() -> str:
        raise NotImplementedError

    @staticmethod
    def auth(secret: Secret) -> httpx.Auth:
        """How the key rides on a request. A tool that wants it elsewhere overrides this."""
        return Bearer(secret)

    @classmethod
    def probe(cls, key: Secret) -> tuple[int, dict]:
        """Whether the tool accepts this key, asked on the paste page: (200, what
        the key points at, for the row's meta) or (the tool's status, {})."""
        raise NotImplementedError

    def account_row(self, row: dict) -> dict:
        meta = dict(row.get("meta") or {})
        status = meta.get("status") or "PENDING"
        return {"name": row["name"], "account_id": str(row["external_id"]), "status": status, "connected": status == "OK",
                **{field: meta.get(field) or "" for field in self.IDENTITY},
                "connected_at": meta.get("connected_at") or "",
                "connect_url": (meta.get("connect_url") or "") if status == "PENDING" and link_is_fresh(meta) else ""}

    def _refresh(self, row: dict) -> dict:
        """Nothing upstream to ask: the row is the connection's state. Re-read, since the
        person may have pasted the key since this call started."""
        return self._resources().get(self.KIND, row["name"]) or row

    def _listing(self, refresh: bool) -> dict:
        rows = self._resources().list(self.KIND)
        accounts = sorted((self.account_row(r) for r in rows),
                          key=lambda r: (not r["connected"], r["connected_at"] or "9", r["name"]))
        connected = [a for a in accounts if a["connected"]]
        if not accounts:
            step = (f"No {self.APP} account is connected: run {self.NS}.account (pick a name, e.g. \"main\") and hand "
                    "connect_url to the person who holds the API key.")
        elif not connected:
            waiting = [a for a in accounts if a["status"] == "PENDING"]
            if waiting and waiting[0]["connect_url"]:
                step = (f"A link was issued for \"{waiting[0]['name']}\" and no key has been pasted yet: the person opens "
                        f"connect_url and pastes the {self.APP} API key there, then run {self.NS}.accounts again.")
            elif waiting:
                step = (f"The link issued for \"{waiting[0]['name']}\" was not used in time: run {self.NS}.account with "
                        f"name \"{waiting[0]['name']}\" for a fresh one.")
            else:
                step = (f"{self.APP} no longer accepts the stored key: run {self.NS}.account with the name to get a "
                        "link and paste the current key.")
        elif len(connected) == 1:
            step = f"Read it with {self.USE}; account_id is optional while \"{connected[0]['name']}\" is the only connection."
        else:
            step = f"Read one with {self.USE} and pass account_id: the name of the connection to read."
        return {"accounts": accounts, "count": len(connected), "total": len(accounts), "next_step": step}

    def _active(self, payload: dict) -> tuple[dict | None, tuple[int, dict] | None]:
        row, refusal = super()._active(payload)
        if refusal:
            return None, refusal
        try:
            key = self._resources().key(str(row["external_id"]))
        except VaultError:
            return None, (409, {"_layer": "vault", "_name": row["name"]})
        if key is None:
            return None, (409, {"_layer": "account", "_status": DISCONNECTED, "_name": row["name"]})
        self._key = key
        return row, None

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if self.is_connection(capability):
                code, body = self.execute_connection(capability, payload)
            else:
                row, refusal = self._active(payload)
                code, body = refusal if refusal else self.run_data(capability, row, payload)
        except httpx.TimeoutException:
            code, body = 408, {"error": f"{self.APP} timed out"}
        except httpx.HTTPError:
            code, body = 502, {"_layer": "network", "_name": payload.get("_name") or ""}
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def execute_connection(self, capability: str, payload: dict) -> tuple[int, dict]:
        if capability == f"{self.NS}.accounts":
            return 200, self._listing(refresh=False)
        res, name = self._resources(), payload["name"]
        if payload.get("disconnect"):
            row = self._resolve(name if payload["_named"] else None)
            res.drop_key(str(row["external_id"]))
            res.remove(self.KIND, row["name"])
            return 200, {"name": row["name"], "account_id": str(row["external_id"]), "status": DISCONNECTED,
                         "connected": False, "_disconnected": True, "_accounts": self._listing(refresh=False)}
        if not payload["_named"] and res.list(self.KIND):
            listing = self._listing(refresh=False)
            return 200, {**listing["accounts"][0], "_accounts": listing, "_reported": True}
        row = res.get(self.KIND, name)
        if row:
            seen = self.account_row(row)
            if seen["connected"] or (seen["status"] == "PENDING" and seen["connect_url"]):
                return 200, {**seen, "_accounts": self._listing(refresh=False)}
            res.drop_key(str(row["external_id"]))
        if not configured():
            return 503, {"_layer": "vault", "_name": name, "_off": True}
        connection_id = "kc_" + secrets.token_hex(12)
        made = time.time()
        url = link_url(link_token(self._org(), self.provider_slug, name, connection_id, made))
        meta = {"status": "PENDING", "connect_url": url, "link_at": now(), "link_made": made, "attempts": 0,
                "return_url": payload.get("_return_url") or ""}
        res.put(self.KIND, name, connection_id, meta)
        seen = self.account_row({"name": name, "external_id": connection_id, "meta": meta})
        return 200, {**seen, "_issued": True, "_accounts": self._listing(refresh=False)}

    def call(self, row: dict, method: str, path: str, body: dict | list | None = None, query: dict | None = None,
             headers: dict | None = None) -> tuple[int, dict]:
        """One request to the tool with this connection's key. `path` is a path of the
        tool's own API: the host is fixed here, never taken from input."""
        if not path.startswith("/"):
            raise err("invalid_request", "a keyed app is called by path.")
        r = send(method, self.base_url().rstrip("/") + path, json=body, params=query,
                 headers={"Accept": "application/json", **(headers or {})}, auth=self.auth(self._key))
        code, out = self.unwrap(r.status_code, {"_layer": "provider", "data": parse_json(r)})
        if code == 401:
            meta = dict(row.get("meta") or {})
            self._resources().put(self.KIND, row["name"], str(row["external_id"]), {**meta, "status": REVOKED})
        return code, {**out, "_name": row["name"]}

    def classify_connection(self, capability: str, response: RawProviderResponse) -> Outcome | None:
        body, code = response.payload, response.status_code
        layer, name = body.get("_layer"), body.get("_name") or "main"
        if code == 408:
            return Outcome("provider_timeout", billable=False,
                           detail=f"{self.APP} timed out; nothing was read. A read is safe to send again.")
        if layer == "network":
            return Outcome("provider_error", billable=False,
                           detail=f"{self.APP} could not be reached; nothing was read. A read is safe to send again.")
        if layer == "vault" and body.get("_off"):
            return Outcome("provider_error", billable=False,
                           detail=f"Connecting {self.APP} with your own key is not switched on yet.")
        if layer == "vault":
            return Outcome("provider_error", billable=False,
                           detail=f"the key stored for the {self.APP} connection \"{name}\" can no longer be opened: run "
                                  f"{self.NS}.account with name \"{name}\" and disconnect:true, then connect it again.")
        if layer == "account":
            return Outcome("provider_error", billable=False,
                           detail=f"the {self.APP} connection \"{name}\" is not active ({body.get('_status')}): run "
                                  f"{self.NS}.account with name \"{name}\", open connect_url and paste the API key, then "
                                  "send this again.")
        if not self.is_connection(capability):
            return None
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"{self.NS} HTTP {code}")
        if capability == f"{self.NS}.accounts":
            return Outcome("succeeded", billable=False, detail="" if body.get("count") else "no connected account")
        detail = ("disconnected" if body.get("_disconnected") else "connect link issued" if body.get("_issued")
                  else "" if body.get("connected") else "waiting for the key")
        return Outcome("succeeded", billable=False, detail=detail)

    def refused(self, code: int, body: dict) -> Outcome:
        if code == 401:
            name = body.get("_name") or "main"
            return Outcome("provider_error", billable=False,
                           detail=f"{self.APP} refused the key stored for \"{name}\": it was rotated or deleted in "
                                  f"{self.APP}. Run {self.NS}.account with name \"{name}\" and paste the current key.")
        return super().refused(code, body)

    def normalize_connection(self, capability: str, b: dict) -> dict:
        if capability == f"{self.NS}.accounts":
            return {k: b.get(k) for k in ("accounts", "count", "total", "next_step")}
        listing = b.get("_accounts") or {}
        out = {k: b.get(k) for k in ("name", "account_id", "status", "connected", "connect_url", *self.IDENTITY)}
        name = b.get("name")
        if b.get("_disconnected"):
            step = (f"The {self.APP} connection \"{name}\" was removed and its stored key deleted. The key itself still "
                    f"works in {self.APP}: rotate it there ({self.KEY_WHERE}) to end it everywhere.")
        elif b.get("connected"):
            step = f"Connected. Read it with {self.USE}" + \
                   (f" and account_id \"{name}\"." if (listing.get("total") or 0) > 1 else ".")
        elif b.get("status") == "PENDING" and b.get("connect_url"):
            step = (f"Give connect_url to the person who holds the {self.APP} API key ({self.KEY_WHERE}): they paste it on "
                    f"that page, which lasts {LINK_TTL_S // 60} minutes. Never ask for the key in the conversation and never "
                    f"pass it to a call. Then run {self.NS}.account with name \"{name}\" again to confirm connected: true.")
        elif b.get("status") == "PENDING":
            step = (f"The link for \"{name}\" was not used in time: run {self.NS}.account with name \"{name}\" for a "
                    "fresh one.")
        else:
            step = f"Run {self.NS}.account with name \"{name}\" to get a fresh link."
        return {**out, "accounts": listing.get("accounts") or [], "count": listing.get("count") or 0, "next_step": step}
