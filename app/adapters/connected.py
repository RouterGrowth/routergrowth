"""Customer-owned app accounts connected through Composio (2026-11-30): what
the adapters over such an account share. Not an adapter itself and not in
LIVE_ADAPTERS: app/adapters/searchconsole.py and googleanalytics.py build on
it. (app/adapters/hubspot.py came first and carries its own copy of this
lifecycle; it is left as it was smoked.)"""

import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from ..config import get_settings
from ..errors import err
from . import composio
from .base import Outcome, RawProviderResponse

_STATUS = {"ACTIVE": "OK", "INITIATED": "PENDING", "INITIALIZING": "PENDING"}
DISCONNECTED = "DISCONNECTED"
REVOKED = "REVOKED"

_SLUG = re.compile(r"[^a-z0-9]+")

LINK_FRESH_S = 120


def label(name) -> str:
    """A connection's name as stored: lowercase letters, digits and dashes, 24 at most."""
    return _SLUG.sub("-", str(name or "main").lower()).strip("-")[:24] or "main"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def link_is_fresh(meta: dict) -> bool:
    """Whether the link kept on a connection row can still be opened."""
    try:
        made = datetime.fromisoformat(str(meta.get("link_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    return 0 <= (datetime.now(timezone.utc) - made).total_seconds() < LINK_FRESH_S


def return_origins() -> set[tuple[str, str]]:
    """Where a hosted sign-in may send the person back: RouterGrowth's own app and dashboard."""
    s = get_settings()
    out = set()
    for base in (s.chat_url, s.public_web_url):
        parts = urlsplit(str(base or ""))
        if parts.scheme and parts.netloc:
            out.add((parts.scheme, parts.netloc))
    return out


class Connected:
    """The connection lifecycle of one app. The adapter sets the class
    attributes and calls the *_connection methods from its own validate_input,
    execute, classify and normalize."""

    provider_slug: str
    KIND: str
    TOOLKIT: str
    NS: str
    APP: str
    USE: str
    HOLDER: str
    IDENTITY: tuple[str, ...] = ()
    context: dict = {}

    def _org(self) -> str:
        org = (self.context or {}).get("organization_id")
        if not org:
            raise err("invalid_request", f"{self.NS} capabilities need an organization context.")
        return str(org)

    def _resources(self):
        res = (self.context or {}).get("resources")
        if res is None:
            raise err("invalid_request", f"{self.NS} capabilities need the organization's resource registry.")
        return res

    def _resolve(self, value) -> dict:
        """The workspace's own connection, from its label, its id, or the only
        one there is. Never a connection id the workspace does not hold."""
        res = self._resources()
        if value is not None and not isinstance(value, str):
            raise err("invalid_request", f"account_id must be a single string: the connection's name from {self.NS}.accounts.")
        wanted = str(value or "").strip()
        if wanted:
            row = res.find_by_external_id(self.KIND, wanted) or res.get(self.KIND, label(wanted))
            if not row:
                raise err("forbidden", f"account_id does not belong to this organization; run {self.NS}.accounts to see the "
                                       f"{self.APP} connections it holds, or {self.NS}.account to connect one.")
            return row
        rows = res.list(self.KIND)
        if not rows:
            raise err("invalid_request", f"No {self.APP} account is connected to this workspace: run {self.NS}.account "
                                         "(pick a name, e.g. \"main\"), open connect_url and approve access.")
        if len(rows) > 1:
            names = ", ".join(sorted(r["name"] for r in rows))
            raise err("invalid_request", f"This workspace holds {len(rows)} {self.APP} connections ({names}): pass "
                                         "account_id with the name of the one to read.")
        return rows[0]

    def _user(self, name: str, meta: dict | None = None) -> str:
        return str((meta or {}).get("user_id") or composio.user_id(self._org(), self.TOOLKIT, name))

    def account_row(self, row: dict) -> dict:
        """One registry row as the customer sees it."""
        meta = dict(row.get("meta") or {})
        status = meta.get("status") or "PENDING"
        return {"name": row["name"], "account_id": str(row["external_id"]), "status": status, "connected": status == "OK",
                **{field: meta.get(field) or "" for field in self.IDENTITY},
                "connected_at": meta.get("connected_at") or "",
                "connect_url": (meta.get("connect_url") or "") if status == "PENDING" and link_is_fresh(meta) else ""}

    def _identify(self, connected_account_id: str, user: str) -> dict:
        """What a fresh connection points at (IDENTITY fields). A courtesy
        read: a failure leaves it unnamed, it never fails the connection."""
        return {}

    def _refresh(self, row: dict) -> dict:
        """The row with its status read from Composio. What is recorded stays
        when Composio does not answer; a 404 means the connection is gone."""
        res, meta = self._resources(), dict(row.get("meta") or {})
        code, account = composio.account(str(row["external_id"]))
        if code == 404:
            status = DISCONNECTED
        elif code >= 400:
            return row
        else:
            raw = str(account.get("status") or "").upper()
            status = _STATUS.get(raw, raw or "PENDING")
        if status == "OK" and meta.get("status") != "OK":
            meta["connected_at"] = meta.get("connected_at") or now()
            meta.pop("connect_url", None)
        if status == "OK" and self.IDENTITY and not any(meta.get(field) for field in self.IDENTITY):
            try:
                meta.update(self._identify(str(row["external_id"]), self._user(row["name"], meta)))
            except httpx.HTTPError:
                pass
        if status != meta.get("status") or meta != (row.get("meta") or {}):
            meta["status"] = status
            res.put(self.KIND, row["name"], str(row["external_id"]), meta)
        return {**row, "meta": meta}

    def _listing(self, refresh: bool) -> dict:
        res = self._resources()
        rows = [self._refresh(r) if refresh else r for r in res.list(self.KIND)]
        accounts = sorted((self.account_row(r) for r in rows),
                          key=lambda r: (not r["connected"], r["connected_at"] or "9", r["name"]))
        connected = [a for a in accounts if a["connected"]]
        if not accounts:
            step = (f"No {self.APP} account is connected: run {self.NS}.account (pick a name, e.g. \"main\") and open "
                    "connect_url.")
        elif not connected:
            waiting = [a for a in accounts if a["status"] == "PENDING"]
            if waiting and waiting[0]["connect_url"]:
                step = (f"A connect link was issued for \"{waiting[0]['name']}\" but nobody has approved it yet: open "
                        f"connect_url now (it lasts a few minutes), then run {self.NS}.accounts again.")
            elif waiting:
                step = (f"The connect link issued for \"{waiting[0]['name']}\" was not approved in time and no longer opens: "
                        f"run {self.NS}.account with name \"{waiting[0]['name']}\" for a fresh one.")
            else:
                step = f"No connection is active: run {self.NS}.account with the name to get a fresh link."
        elif len(connected) == 1:
            step = f"Read it with {self.USE}; account_id is optional while \"{connected[0]['name']}\" is the only connection."
        else:
            step = f"Read one with {self.USE} and pass account_id: the name of the connection to read."
        return {"accounts": accounts, "count": len(connected), "total": len(accounts), "next_step": step}

    def _active(self, payload: dict) -> tuple[dict | None, tuple[int, dict] | None]:
        """The connection a data call names, when it is usable right now:
        (row, None), or (None, the answer that says why not)."""
        res, name = self._resources(), payload["_name"]
        row = res.get(self.KIND, name)
        if not row or str(row["external_id"]) != payload["account_id"]:
            return None, (409, {"_layer": "account", "_status": DISCONNECTED, "_name": name})
        if (row.get("meta") or {}).get("status") != "OK":
            row = self._refresh(row)
        meta = dict(row.get("meta") or {})
        if meta.get("status") != "OK":
            return None, (409, {"_layer": "account", "_status": meta.get("status") or "PENDING", "_name": name})
        return {**row, "meta": meta}, None

    def _proxy(self, row: dict, method: str, url: str, body: dict | None = None, query: dict | None = None) -> tuple[int, dict]:
        """One request to the app as this connection. A 401 from the app itself
        means the access was withdrawn there: the row says so from then on."""
        meta = dict(row.get("meta") or {})
        code, out = composio.proxy(str(row["external_id"]), self._user(row["name"], meta), method, url, body=body, query=query)
        if code == 401 and out.get("_layer") == "provider":
            self._resources().put(self.KIND, row["name"], str(row["external_id"]), {**meta, "status": REVOKED})
        return code, {**out, "_name": row["name"]}

    def is_connection(self, capability: str) -> bool:
        return capability in (f"{self.NS}.accounts", f"{self.NS}.account")

    def validate_connection(self, capability: str, payload: dict) -> dict:
        self._org()
        if capability == f"{self.NS}.accounts":
            return {}
        named = bool(str(payload.get("name") or "").strip())
        if payload.get("disconnect") not in (None, False, True):
            raise err("invalid_request", "disconnect must be true or false.")
        back = str(payload.get("return_url") or "").strip()
        if back:
            parts = urlsplit(back)
            if (parts.scheme, parts.netloc) not in return_origins():
                raise err("invalid_request", "return_url must be a page of the RouterGrowth app or dashboard; leave it out "
                                             "to end on the connection provider's own confirmation page.")
        return {"name": label(payload.get("name")), "_named": named, "disconnect": bool(payload.get("disconnect")),
                "_return_url": back}

    def bound(self, payload: dict) -> dict:
        """The connection a data call reads, resolved at validation so a
        workspace with none is told before anything runs."""
        row = self._resolve(payload.get("account_id"))
        return {"account_id": str(row["external_id"]), "_name": row["name"]}

    def execute_connection(self, capability: str, payload: dict) -> tuple[int, dict]:
        if capability == f"{self.NS}.accounts":
            return 200, self._listing(refresh=True)
        res, name = self._resources(), payload["name"]
        if payload.get("disconnect"):
            row = self._resolve(name if payload["_named"] else None)
            code, body = composio.delete(str(row["external_id"]))
            if code >= 400 and code != 404:
                return code, {**body, "_layer": "composio", "_name": row["name"]}
            res.remove(self.KIND, row["name"])
            return 200, {"name": row["name"], "account_id": str(row["external_id"]), "status": DISCONNECTED,
                         "connected": False, "_disconnected": True, "_accounts": self._listing(refresh=False)}
        if not payload["_named"] and res.list(self.KIND):
            listing = self._listing(refresh=True)
            first = listing["accounts"][0]
            return 200, {**first, "_accounts": listing, "_reported": True}
        row = res.get(self.KIND, name)
        if row:
            row = self._refresh(row)
            seen = self.account_row(row)
            if seen["connected"] or (seen["status"] == "PENDING" and seen["connect_url"]):
                return 200, {**seen, "_accounts": self._listing(refresh=False)}
            composio.delete(str(row["external_id"]))
        user = composio.user_id(self._org(), self.TOOLKIT, name)
        code, link = composio.connect_link(user, self.TOOLKIT, callback_url=payload.get("_return_url") or "")
        if code >= 400:
            return code, {**link, "_layer": "composio"}
        meta = {"status": "PENDING", "user_id": user, "connect_url": str(link["redirect_url"]), "link_at": now()}
        res.put(self.KIND, name, str(link["connected_account_id"]), meta)
        seen = self.account_row({"name": name, "external_id": link["connected_account_id"], "meta": meta})
        return 200, {**seen, "_issued": True, "_accounts": self._listing(refresh=False)}

    def classify_connection(self, capability: str, response: RawProviderResponse) -> Outcome | None:
        """The outcome when the connection layer decided it; None when the
        app itself answered a data call and the adapter has to read it."""
        body, code = response.payload, response.status_code
        layer, name = body.get("_layer"), body.get("_name") or "main"
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="the connection provider timed out; nothing was read. "
                                                                      "A read is safe to send again.")
        if layer == "account":
            return Outcome("provider_error", billable=False,
                           detail=f"the {self.APP} connection \"{name}\" is not active ({body.get('_status')}): run "
                                  f"{self.NS}.account with name \"{name}\", open connect_url and approve access, then send "
                                  "this again.")
        if layer == "composio":
            if code == 429:
                return Outcome("provider_rate_limited", billable=False, detail="the connection provider's rate limit; try again shortly.")
            if code in (401, 403):
                return Outcome("provider_error", billable=False,
                               detail=f"composio rejected the platform key or its permissions: {composio.detail(body) or code}")
            return Outcome("provider_error", billable=False, detail=f"composio HTTP {code}: {composio.detail(body) or 'no detail'}")
        if not self.is_connection(capability):
            return None
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"composio HTTP {code}: {composio.detail(body) or 'no detail'}")
        if capability == f"{self.NS}.accounts":
            return Outcome("succeeded", billable=False, detail="" if body.get("count") else "no connected account")
        detail = ("disconnected" if body.get("_disconnected") else "connect link issued" if body.get("_issued")
                  else "" if body.get("connected") else "waiting for approval")
        return Outcome("succeeded", billable=False, detail=detail)

    def normalize_connection(self, capability: str, b: dict) -> dict:
        if capability == f"{self.NS}.accounts":
            return {k: b.get(k) for k in ("accounts", "count", "total", "next_step")}
        listing = b.get("_accounts") or {}
        out = {k: b.get(k) for k in ("name", "account_id", "status", "connected", "connect_url", *self.IDENTITY)}
        if b.get("_disconnected"):
            step = (f"The {self.APP} connection \"{b.get('name')}\" was removed here and at the connection provider. "
                    f"To withdraw the access on {self.APP}'s side too, remove the app in that account's own settings.")
        elif b.get("connected"):
            step = f"Connected. Read it with {self.USE}" + \
                   (f" and account_id \"{b.get('name')}\"." if (listing.get("total") or 0) > 1 else ".")
        elif b.get("status") == "PENDING" and b.get("connect_url"):
            step = (f"Open connect_url now and approve access as {self.HOLDER}: the link lasts a few minutes. Then run "
                    f"{self.NS}.account with name \"{b.get('name')}\" again to confirm connected: true; if the link was "
                    "not opened in time, the same call gives a fresh one.")
        elif b.get("status") == "PENDING":
            step = (f"The connect link for \"{b.get('name')}\" was not approved in time and no longer opens: run "
                    f"{self.NS}.account with name \"{b.get('name')}\" for a fresh one.")
        else:
            step = f"Run {self.NS}.account with name \"{b.get('name')}\" to get a fresh link."
        return {**out, "accounts": listing.get("accounts") or [], "count": listing.get("count") or 0, "next_step": step}
