"""Live HubSpot adapter (2026-11-27): push contacts into the customer's own
HubSpot portal. The sign-in is OAuth on a page Composio hosts; Composio keeps
and refreshes the token and forwards RouterGrowth's request to HubSpot
(app/adapters/composio.py). RouterGrowth stores a connected-account id and the
portal it points at, never a token.

  hubspot.accounts → every HubSpot connection the workspace holds, each with
                     its live status (GET /connected_accounts/{id}) and the
                     portal behind it. Free; run it first.
  hubspot.account  → a Connect Link for a named connection (POST
                     /tool_router/session, then .../link), its status once
                     the holder approved, or with disconnect:true its
                     removal (DELETE /connected_accounts/{id}). Without a
                     name it reports what is connected instead of minting a
                     link for "main".
  hubspot.upsert   → POST /crm/v3/objects/contacts/batch/upsert through the
                     proxy: up to 100 contacts a call, matched on email, so a
                     contact that exists is updated and a new one is created.
                     Fields come in plain names (first_name, job_title,
                     linkedin_url, ...) or as the rows people.search and
                     contact.find return (name, title, profile_url, domain);
                     `properties` carries any HubSpot internal name as is.
                     An empty value is never sent, so a push cannot blank a
                     field that is already filled in the CRM."""

import re
import time
from datetime import datetime, timezone

import httpx

from .. import entities
from ..errors import err
from ..pricing import price
from . import composio
from .base import Outcome, Quote, RawProviderResponse, Secret
from .connected import link_is_fresh

KIND = "hubspot_account"
TOOLKIT = "hubspot"
MAX_CONTACTS = 100
CALL_USD = 0.0
UPSERT_PATH = "/crm/v3/objects/contacts/batch/upsert"
PORTAL_PATH = "/account-info/v3/details"

ENDPOINTS: dict[str, list[str]] = {
    "hubspot.accounts": ["/connected_accounts/{id}"],
    "hubspot.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "hubspot.upsert": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = {"hubspot.accounts", "hubspot.account", "hubspot.upsert"}
PRICING: dict[str, dict[str, int]] = {
    "hubspot.accounts": {"base": 0, "per_result": 0},
    "hubspot.account": {"base": 0, "per_result": 0},
    "hubspot.upsert": {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0},
}

_STATUS = {"ACTIVE": "OK", "INITIATED": "PENDING", "INITIALIZING": "PENDING"}
DISCONNECTED = "DISCONNECTED"
REVOKED = "REVOKED"

FIELDS: dict[str, str] = {
    "email": "email",
    "first_name": "firstname", "firstname": "firstname",
    "last_name": "lastname", "lastname": "lastname",
    "job_title": "jobtitle", "jobtitle": "jobtitle", "title": "jobtitle",
    "company": "company", "company_name": "company",
    "phone": "phone", "mobile_phone": "mobilephone", "mobilephone": "mobilephone",
    "website": "website", "domain": "website", "company_domain": "website",
    "linkedin_url": "hs_linkedin_url", "profile_url": "hs_linkedin_url",
    "city": "city", "state": "state", "country": "country",
    "lifecycle_stage": "lifecyclestage", "lifecyclestage": "lifecyclestage",
    "lead_status": "hs_lead_status", "hs_lead_status": "hs_lead_status",
}
_WEAK = {"title", "profile_url", "domain", "company_domain", "company_name"}
_CONTROL = {"name", "properties"}
OPTIONAL = {"hs_linkedin_url"}

_SLUG = re.compile(r"[^a-z0-9]+")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PROPERTY = re.compile(r"^[a-z][a-z0-9_]{0,99}$")
_MISSING = re.compile(r'Property \\*"([a-z][a-z0-9_]*)\\*" does not exist|PROPERTY_DOESNT_EXIST\\*",\s*\\*"name\\*":\s*\\*"([a-z][a-z0-9_]*)')
UNVERIFIED_NOTE = ("HubSpot shows a \"Connecting an unverified app\" notice on the approval page for now: continue past it. "
                   "The person who opens the link needs the right to install apps in that HubSpot portal.")


def label(name) -> str:
    """A connection's name as stored: lowercase letters, digits and dashes, 24 at most."""
    return _SLUG.sub("-", str(name or "main").lower()).strip("-")[:24] or "main"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def account_row(row: dict) -> dict:
    """One registry row as the customer sees it."""
    meta = dict(row.get("meta") or {})
    status = meta.get("status") or "PENDING"
    return {"name": row["name"], "account_id": str(row["external_id"]), "status": status, "connected": status == "OK",
            "portal_id": meta.get("portal_id") or "", "hub_domain": meta.get("hub_domain") or "",
            "connected_at": meta.get("connected_at") or "",
            "connect_url": (meta.get("connect_url") or "") if status == "PENDING" and link_is_fresh(meta) else ""}


def _scalar(value) -> str | None:
    """A property value as HubSpot takes it, or None when there is nothing to
    write: empty values are skipped so a push never blanks a filled field."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = entities.decode(value).strip()
        return text or None
    return None


def contact_input(item, index: int) -> tuple[dict, list[str]]:
    """One contact as a batch upsert input, plus the fields left out because
    they are not something a contact property can hold."""
    if not isinstance(item, dict):
        raise err("invalid_request", f"contacts[{index}] must be an object with at least an email.")
    email = str(item.get("email") or "").strip().lower()
    if not _EMAIL.fullmatch(email):
        raise err("invalid_request", f"contacts[{index}].email is required and must be an email address: HubSpot matches "
                                     "contacts on it. Find a missing one with contact.find first.")
    props: dict[str, str] = {}
    ignored: list[str] = []
    for key, raw in item.items():
        if key in _CONTROL:
            continue
        target = FIELDS.get(key)
        value = _scalar(raw)
        if target is None:
            ignored.append(key)
            continue
        if value is None:
            continue
        if key == "profile_url" and "linkedin.com" not in value.lower():
            continue
        if key in _WEAK:
            props.setdefault(target, value)
        else:
            props[target] = value
    name = _scalar(item.get("name"))
    if name and "firstname" not in props and "lastname" not in props:
        first, _, last = name.partition(" ")
        props["firstname"] = first
        if last.strip():
            props["lastname"] = last.strip()
    extra = item.get("properties")
    if extra is not None:
        if not isinstance(extra, dict):
            raise err("invalid_request", f"contacts[{index}].properties must be an object of HubSpot property names and values.")
        for key, raw in extra.items():
            if not isinstance(key, str) or not _PROPERTY.fullmatch(key):
                raise err("invalid_request", f"contacts[{index}].properties: \"{key}\" is not a HubSpot internal property "
                                             "name (lowercase letters, digits and underscores, e.g. hs_lead_status).")
            value = _scalar(raw)
            if value is not None:
                props[key] = value
    props["email"] = email
    return {"idProperty": "email", "id": email, "properties": props}, ignored


def missing_properties(body: dict) -> list[str]:
    """The property names HubSpot says this portal does not have, from a 400."""
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    text = str(data.get("message") or "") + " " + str(data.get("errors") or "")
    if "does not exist" not in text and "PROPERTY_DOESNT_EXIST" not in text:
        return []
    return sorted({a or b for a, b in _MISSING.findall(text)})


def _hubspot_detail(body: dict) -> str:
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return str(data.get("message") or data.get("raw") or data.get("category") or "").strip()[:500]


class HubSpotAdapter:
    provider_slug = "hubspot"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _org(self) -> str:
        org = (self.context or {}).get("organization_id")
        if not org:
            raise err("invalid_request", "hubspot capabilities need an organization context.")
        return str(org)

    def _resources(self):
        res = (self.context or {}).get("resources")
        if res is None:
            raise err("invalid_request", "hubspot capabilities need the organization's resource registry.")
        return res

    def _resolve(self, value) -> dict:
        """The workspace's own connection, from its label, its id, or the only
        one there is. Never a connection id the workspace does not hold."""
        res = self._resources()
        if value is not None and not isinstance(value, str):
            raise err("invalid_request", "account_id must be a single string: the connection's name from hubspot.accounts.")
        wanted = str(value or "").strip()
        if wanted:
            row = res.find_by_external_id(KIND, wanted) or res.get(KIND, label(wanted))
            if not row:
                raise err("forbidden", "account_id does not belong to this organization; run hubspot.accounts to see the "
                                       "HubSpot connections it holds, or hubspot.account to connect one.")
            return row
        rows = res.list(KIND)
        if not rows:
            raise err("invalid_request", "No HubSpot portal is connected to this workspace: run hubspot.account (pick a "
                                         "name, e.g. \"main\"), open connect_url and approve access.")
        if len(rows) > 1:
            names = ", ".join(sorted(r["name"] for r in rows))
            raise err("invalid_request", f"This workspace holds {len(rows)} HubSpot connections ({names}): pass account_id "
                                         "with the name of the one to write to.")
        return rows[0]

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"hubspot does not serve {capability}.")
        self._org()
        if capability == "hubspot.accounts":
            return {}
        if capability == "hubspot.account":
            named = bool(str(payload.get("name") or "").strip())
            if payload.get("disconnect") not in (None, False, True):
                raise err("invalid_request", "disconnect must be true or false.")
            return {"name": label(payload.get("name")), "_named": named, "disconnect": bool(payload.get("disconnect"))}
        contacts = payload.get("contacts")
        if not isinstance(contacts, list) or not contacts:
            raise err("invalid_request", "contacts is required: an array of 1 to 100 contacts, each with an email.")
        if len(contacts) > MAX_CONTACTS:
            raise err("invalid_request", f"contacts holds {len(contacts)} rows; HubSpot takes at most {MAX_CONTACTS} a call. "
                                         "Send the rest in the next call.")
        row = self._resolve(payload.get("account_id"))
        by_email: dict[str, dict] = {}
        ignored: set[str] = set()
        for i, item in enumerate(contacts):
            entry, skipped = contact_input(item, i)
            ignored.update(skipped)
            if entry["id"] in by_email:
                by_email[entry["id"]]["properties"].update(entry["properties"])
            else:
                by_email[entry["id"]] = entry
        return {"account_id": str(row["external_id"]), "_name": row["name"], "inputs": list(by_email.values()),
                "_ignored": sorted(ignored), "_merged": len(contacts) - len(by_email)}

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=PRICING[capability]["base"])

    def _user(self, name: str, meta: dict | None = None) -> str:
        return str((meta or {}).get("user_id") or composio.user_id(self._org(), TOOLKIT, name))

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
            meta["connected_at"] = meta.get("connected_at") or _now()
            meta.pop("connect_url", None)
        if status == "OK" and not meta.get("portal_id"):
            meta.update(self._portal(str(row["external_id"]), self._user(row["name"], meta)))
        if status != meta.get("status") or meta != (row.get("meta") or {}):
            meta["status"] = status
            res.put(KIND, row["name"], str(row["external_id"]), meta)
        return {**row, "meta": meta}

    @staticmethod
    def _portal(connected_account_id: str, user: str) -> dict:
        """Which HubSpot portal a connection writes to. A courtesy read: a
        failure leaves the portal unnamed, it never fails the connection."""
        try:
            code, body = composio.proxy(connected_account_id, user, "GET", PORTAL_PATH)
        except httpx.HTTPError:
            return {}
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if code != 200 or not data.get("portalId"):
            return {}
        return {"portal_id": str(data["portalId"]), "hub_domain": str(data.get("uiDomain") or "app.hubspot.com")}

    def _listing(self, refresh: bool) -> dict:
        res = self._resources()
        rows = [self._refresh(r) if refresh else r for r in res.list(KIND)]
        accounts = sorted((account_row(r) for r in rows), key=lambda r: (not r["connected"], r["connected_at"] or "9", r["name"]))
        connected = [a for a in accounts if a["connected"]]
        if not accounts:
            step = "No HubSpot portal is connected: run hubspot.account (pick a name, e.g. \"main\") and open connect_url."
        elif not connected:
            waiting = [a for a in accounts if a["status"] == "PENDING"]
            if waiting and waiting[0]["connect_url"]:
                step = (f"A connect link was issued for \"{waiting[0]['name']}\" but nobody has approved it yet: open "
                        "connect_url now (it lasts a few minutes), then run hubspot.accounts again.")
            elif waiting:
                step = (f"The connect link issued for \"{waiting[0]['name']}\" was not approved in time and no longer opens: "
                        f"run hubspot.account with name \"{waiting[0]['name']}\" for a fresh one.")
            else:
                step = "No connection is active: run hubspot.account with the name to get a fresh link."
        elif len(connected) == 1:
            step = f"Push contacts with hubspot.upsert; account_id is optional while \"{connected[0]['name']}\" is the only connection."
        else:
            step = "Push contacts with hubspot.upsert and pass account_id: the name of the portal to write to."
        return {"accounts": accounts, "count": len(connected), "total": len(accounts), "next_step": step}

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        try:
            if capability == "hubspot.accounts":
                code, body = 200, self._listing(refresh=True)
            elif capability == "hubspot.account":
                code, body = self._execute_account(payload)
            else:
                code, body = self._execute_upsert(payload)
        except httpx.TimeoutException:
            code, body = 408, {"error": "composio timed out"}
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    def _execute_account(self, payload: dict) -> tuple[int, dict]:
        res, name = self._resources(), payload["name"]
        if payload.get("disconnect"):
            row = self._resolve(name if payload["_named"] else None)
            code, body = composio.delete(str(row["external_id"]))
            if code >= 400 and code != 404:
                return code, {**body, "_layer": "composio", "_name": row["name"]}
            res.remove(KIND, row["name"])
            return 200, {"name": row["name"], "account_id": str(row["external_id"]), "status": DISCONNECTED,
                         "connected": False, "_disconnected": True, "_accounts": self._listing(refresh=False)}
        if not payload["_named"] and res.list(KIND):
            listing = self._listing(refresh=True)
            first = listing["accounts"][0]
            return 200, {**first, "_accounts": listing, "_reported": True}
        row = res.get(KIND, name)
        if row:
            row = self._refresh(row)
            seen = account_row(row)
            if seen["connected"] or (seen["status"] == "PENDING" and seen["connect_url"]):
                return 200, {**seen, "_accounts": self._listing(refresh=False)}
            composio.delete(str(row["external_id"]))
        user = composio.user_id(self._org(), TOOLKIT, name)
        code, link = composio.connect_link(user, TOOLKIT)
        if code >= 400:
            return code, {**link, "_layer": "composio"}
        meta = {"status": "PENDING", "user_id": user, "connect_url": str(link["redirect_url"]), "link_at": _now()}
        res.put(KIND, name, str(link["connected_account_id"]), meta)
        seen = account_row({"name": name, "external_id": link["connected_account_id"], "meta": meta})
        return 200, {**seen, "_issued": True, "_accounts": self._listing(refresh=False)}

    def _execute_upsert(self, payload: dict) -> tuple[int, dict]:
        res, name = self._resources(), payload["_name"]
        row = res.get(KIND, name)
        if not row or str(row["external_id"]) != payload["account_id"]:
            return 409, {"_layer": "account", "_status": DISCONNECTED, "_name": name}
        if (row.get("meta") or {}).get("status") != "OK":
            row = self._refresh(row)
        meta = dict(row.get("meta") or {})
        if meta.get("status") != "OK":
            return 409, {"_layer": "account", "_status": meta.get("status") or "PENDING", "_name": name}
        user, inputs, dropped = self._user(name, meta), payload["inputs"], []
        code, body = composio.proxy(payload["account_id"], user, "POST", UPSERT_PATH, body={"inputs": inputs})
        missing = missing_properties(body) if code == 400 else []
        if missing and set(missing) <= OPTIONAL:
            dropped = missing
            inputs = [{**i, "properties": {k: v for k, v in i["properties"].items() if k not in missing}} for i in inputs]
            code, body = composio.proxy(payload["account_id"], user, "POST", UPSERT_PATH, body={"inputs": inputs})
        if code == 401 and body.get("_layer") == "provider":
            res.put(KIND, name, payload["account_id"], {**meta, "status": REVOKED})
        return code, {**body, "_name": name, "_portal_id": meta.get("portal_id") or "", "_hub_domain": meta.get("hub_domain") or "",
                      "_dropped": dropped, "_sent": len(inputs), "_ignored": payload.get("_ignored") or [],
                      "_merged": payload.get("_merged") or 0}

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        body, code = response.payload, response.status_code
        layer, name = body.get("_layer"), body.get("_name") or "main"
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="composio timed out; nothing is known to be written. "
                                                                      "An upsert is safe to send again: it matches on email.")
        if layer == "account":
            return Outcome("provider_error", billable=False,
                           detail=f"the HubSpot connection \"{name}\" is not active ({body.get('_status')}): run hubspot.account "
                                  f"with name \"{name}\", open connect_url and approve access, then send this again. "
                                  "Nothing was written.")
        if layer == "composio":
            if code == 429:
                return Outcome("provider_rate_limited", billable=False, detail="composio rate limit; nothing was written.")
            if code in (401, 403):
                return Outcome("provider_error", billable=False,
                               detail=f"composio rejected the platform key or its permissions: {composio.detail(body) or code}")
            return Outcome("provider_error", billable=False, detail=f"composio HTTP {code}: {composio.detail(body) or 'no detail'}")
        if capability in ("hubspot.accounts", "hubspot.account"):
            if code >= 400:
                return Outcome("provider_error", billable=False, detail=f"composio HTTP {code}: {composio.detail(body) or 'no detail'}")
            if capability == "hubspot.accounts":
                return Outcome("succeeded", billable=False, detail="" if body.get("count") else "no connected portal")
            detail = ("disconnected" if body.get("_disconnected") else "connect link issued" if body.get("_issued")
                      else "" if body.get("connected") else "waiting for approval")
            return Outcome("succeeded", billable=False, detail=detail)
        detail = _hubspot_detail(body)
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail=f"HubSpot rate limit: {detail or 'too many requests'}. "
                                                                           "Nothing was written; wait and send the batch again.")
        if code == 401:
            return Outcome("provider_error", billable=False,
                           detail=f"HubSpot refused the connection \"{name}\": the app was removed from the portal or its "
                                  f"access lapsed. Run hubspot.account with name \"{name}\" to reconnect. Nothing was written.")
        if code == 403:
            return Outcome("provider_error", billable=False,
                           detail=f"HubSpot refused the write: {detail or 'missing permission'}. The connection needs the "
                                  "contacts write scope, and the person who approved it needs that right in the portal.")
        if code == 400:
            missing = missing_properties(body)
            hint = (f" This portal has no contact property named {', '.join(missing)}: create it in HubSpot or leave it out."
                    if missing else "")
            return Outcome("provider_error", billable=False,
                           detail=f"HubSpot refused the batch: {detail or 'validation error'}.{hint} Nothing was written.")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"HubSpot HTTP {code}: {detail or 'no detail'}")
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        results = data.get("results")
        if isinstance(results, list) and results:
            failed = len(data.get("errors") or []) if isinstance(data.get("errors"), list) else 0
            return Outcome("succeeded", billable=True, detail=f"{failed} contact(s) refused by HubSpot" if failed else "")
        return Outcome("provider_error", billable=False, detail="HubSpot returned no contact records")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if capability != "hubspot.upsert" or response.status_code >= 400:
            return 0, "estimated"
        return round(CALL_USD * 1_000_000), "estimated"

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if capability == "hubspot.accounts":
            return {k: b.get(k) for k in ("accounts", "count", "total", "next_step")}
        if capability == "hubspot.account":
            listing = b.get("_accounts") or {}
            out = {k: b.get(k) for k in ("name", "account_id", "status", "connected", "connect_url", "portal_id", "hub_domain")}
            if b.get("_disconnected"):
                step = f"The HubSpot connection \"{b.get('name')}\" was removed here and at the connection provider. " \
                       "To take the app out of HubSpot too, uninstall it under Connected apps in the portal's settings."
            elif b.get("connected"):
                portal = f" (portal {b.get('portal_id')})" if b.get("portal_id") else ""
                step = f"Connected to HubSpot{portal}. Push contacts with hubspot.upsert" + \
                       (f" and account_id \"{b.get('name')}\"." if (listing.get("total") or 0) > 1 else ".")
            elif b.get("status") == "PENDING" and b.get("connect_url"):
                step = (f"Open connect_url now (the link lasts a few minutes), sign in to HubSpot, choose the portal and "
                        f"approve access. Then run hubspot.account with name \"{b.get('name')}\" again to confirm "
                        f"connected: true; if the link was not opened in time, the same call gives a fresh one. {UNVERIFIED_NOTE}")
            elif b.get("status") == "PENDING":
                step = (f"The connect link for \"{b.get('name')}\" was not approved in time and no longer opens: run "
                        f"hubspot.account with name \"{b.get('name')}\" for a fresh one.")
            else:
                step = f"Run hubspot.account with name \"{b.get('name')}\" to get a fresh link."
            return {**out, "accounts": listing.get("accounts") or [], "count": listing.get("count") or 0, "next_step": step}
        data = b.get("data") if isinstance(b.get("data"), dict) else {}
        portal, host = b.get("_portal_id") or "", b.get("_hub_domain") or "app.hubspot.com"
        contacts, created = [], 0
        for r in data.get("results") or []:
            if not isinstance(r, dict):
                continue
            props = r.get("properties") if isinstance(r.get("properties"), dict) else {}
            new = r.get("new") if isinstance(r.get("new"), bool) else (bool(r.get("createdAt")) and r.get("createdAt") == r.get("updatedAt"))
            created += 1 if new else 0
            rid = str(r.get("id") or "")
            contacts.append({"email": props.get("email") or "", "id": rid, "created": bool(new),
                             "url": f"https://{host}/contacts/{portal}/record/0-1/{rid}" if portal and rid else ""})
        failed = [{"message": str(e.get("message") or ""), "category": str(e.get("category") or "")}
                  for e in (data.get("errors") or []) if isinstance(e, dict)]
        notes = []
        if b.get("_dropped"):
            notes.append(f"This portal has no {', '.join(b['_dropped'])} property, so it was left out.")
        if b.get("_ignored"):
            notes.append(f"Not contact fields, left out: {', '.join(b['_ignored'])}. Send a custom field under properties "
                         "with its HubSpot internal name.")
        if b.get("_merged"):
            notes.append(f"{b['_merged']} row(s) repeated an email and were merged into one contact.")
        return {"account": b.get("_name") or "", "portal_id": portal, "count": len(contacts), "created": created,
                "updated": len(contacts) - created, "contacts": contacts, "failed": failed,
                "dropped_properties": b.get("_dropped") or [], "ignored_fields": b.get("_ignored") or [],
                "note": " ".join(notes)}
