"""Salesforce adapter (2026-12-03): the customer's own Salesforce org, connected through Composio
(toolkit `salesforce`, Composio-managed OAuth; a My Domain or sandbox org names its login
subdomain on the connect page). Composio keeps and refreshes the token and forwards
RouterGrowth's request to the Salesforce REST API (app/adapters/composio.py, lifecycle in
app/adapters/connected.py, dispatch in app/adapters/connected_app.py).

  salesforce.accounts → every Salesforce connection the workspace holds. Free.
  salesforce.account  → a Connect Link for a named connection, its status, or its removal.
  salesforce.query    → GET /services/data/vXX/query: a SOQL SELECT, read only, with the next
                        page's cursor (nextRecordsUrl).
  salesforce.upsert   → leads (default) or contacts matched on email: one SOQL read of the
                        emails, then PATCH /composite/sobjects for the ones already there and
                        POST /composite/sobjects for the new ones (allOrNone false, so one bad
                        row does not stop the others). Like hubspot.upsert, an empty value is
                        never sent, so a push cannot blank a filled field."""

import re
from urllib.parse import urlsplit

from ..errors import err
from ..pricing import price
from . import composio
from .base import Outcome
from .connected_app import ConnectedApp, data, items, text

KIND = "salesforce_account"
TOOLKIT = "salesforce"
VERSION = "v62.0"
CALL_USD = 0.0
MAX_RECORDS = 100
DEFAULT_LIMIT = 200
OBJECTS = ("Lead", "Contact")

ENDPOINTS: dict[str, list[str]] = {
    "salesforce.accounts": ["/connected_accounts/{id}"],
    "salesforce.account": ["/tool_router/session", "/tool_router/session/{id}/link", "/connected_accounts/{id}"],
    "salesforce.query": ["/tools/execute/proxy"],
    "salesforce.upsert": ["/tools/execute/proxy"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(CALL_USD) if CALL_USD else 0, "per_result": 0} for cap in ENDPOINTS}
LIMITS: dict[str, int] = {"salesforce.query": DEFAULT_LIMIT}

COMMON = {"email": "Email", "first_name": "FirstName", "firstname": "FirstName", "last_name": "LastName",
          "lastname": "LastName", "job_title": "Title", "title": "Title", "phone": "Phone",
          "mobile_phone": "MobilePhone", "lead_source": "LeadSource", "description": "Description"}
FIELDS = {
    "Lead": {**COMMON, "company": "Company", "company_name": "Company", "website": "Website", "domain": "Website",
             "company_domain": "Website", "city": "City", "state": "State", "country": "Country",
             "status": "Status", "industry": "Industry"},
    "Contact": {**COMMON, "city": "MailingCity", "state": "MailingState", "country": "MailingCountry",
                "department": "Department"},
}
_WEAK = {"title", "company_name", "domain", "company_domain"}
_CONTROL = {"name", "fields"}
NO_COMPANY = "[not provided]"

_EMAIL = re.compile(r"^[^@\s'\\]+@[^@\s'\\]+\.[^@\s'\\]+$")
_API_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")
_CURSOR = re.compile(r"^/services/data/v\d+\.\d/query/[A-Za-z0-9-]+$")
_HAS_LIMIT = re.compile(r"\blimit\s+\d+", re.I)


def instance_of(url: str) -> str:
    """https://acme.my.salesforce.com from any URL on that host; "" for a host outside salesforce.com."""
    parts = urlsplit(str(url or ""))
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (host == "salesforce.com" or host.endswith(".salesforce.com")):
        return ""
    return f"https://{host}"


def _scalar(value) -> str | None:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip() or None
    return None


def record_input(item, index: int, obj: str) -> tuple[dict, list[str]]:
    """One row as Salesforce fields, plus the keys left out because no field holds them."""
    if not isinstance(item, dict):
        raise err("invalid_request", f"records[{index}] must be an object with at least an email.")
    email = str(item.get("email") or "").strip().lower()
    if not _EMAIL.fullmatch(email):
        raise err("invalid_request", f"records[{index}].email is required and must be an email address: records are matched "
                                     "on it. Find a missing one with contact.find first.")
    mapping, props, ignored = FIELDS[obj], {}, []
    for key, raw in item.items():
        if key in _CONTROL:
            continue
        target = mapping.get(key)
        if target is None:
            ignored.append(key)
            continue
        value = _scalar(raw)
        if value is None:
            continue
        if key in _WEAK:
            props.setdefault(target, value)
        else:
            props[target] = value
    name = _scalar(item.get("name"))
    if name and "FirstName" not in props and "LastName" not in props:
        first, _, last = name.partition(" ")
        if last.strip():
            props["FirstName"], props["LastName"] = first, last.strip()
        else:
            props["LastName"] = first
    extra = item.get("fields")
    if extra is not None:
        if not isinstance(extra, dict):
            raise err("invalid_request", f"records[{index}].fields must be an object of Salesforce field API names and values.")
        for key, raw in extra.items():
            if not isinstance(key, str) or not _API_NAME.fullmatch(key):
                raise err("invalid_request", f"records[{index}].fields: \"{key}\" is not a Salesforce field API name "
                                             "(e.g. Lead_Score__c).")
            value = _scalar(raw)
            if value is not None:
                props[key] = value
    props["Email"] = email
    return props, ignored


def soql_quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def clean(record):
    """A record without Salesforce's attributes blocks, its type kept."""
    if isinstance(record, list):
        return [clean(r) for r in record]
    if not isinstance(record, dict):
        return record
    out = {}
    attributes = record.get("attributes")
    if isinstance(attributes, dict) and attributes.get("type"):
        out["type"] = attributes["type"]
    for k, v in record.items():
        if k != "attributes":
            out[k] = clean(v)
    return out


class SalesforceAdapter(ConnectedApp):
    provider_slug = "salesforce"
    KIND, TOOLKIT, NS = KIND, TOOLKIT, "salesforce"
    APP, USE, WHAT = "Salesforce", "salesforce.query", "that object or field"
    HOLDER = "a Salesforce user with API access (a My Domain or sandbox org enters its login subdomain on that page)"
    IDENTITY = ("user", "instance_url")
    ENDPOINTS = ENDPOINTS
    context: dict = {}

    def detail(self, body: dict) -> str:
        inner = data(body)
        errors = inner.get("raw") if isinstance(inner.get("raw"), list) else [inner]
        said = [f"{e.get('message')} ({e.get('errorCode')})" if e.get("errorCode") else str(e.get("message") or "")
                for e in items(errors) if e.get("message")]
        return "; ".join(said)[:500] or super().detail(body)

    def _identify(self, connected_account_id: str, user: str) -> dict:
        for url in ("/services/oauth2/userinfo", "https://login.salesforce.com/services/oauth2/userinfo",
                    "https://test.salesforce.com/services/oauth2/userinfo"):
            code, body = composio.proxy(connected_account_id, user, "GET", url)
            inner = data(body) if code == 200 else {}
            if not inner.get("user_id") and not inner.get("email"):
                continue
            urls = inner.get("urls") if isinstance(inner.get("urls"), dict) else {}
            out = {"user": str(inner.get("email") or inner.get("preferred_username") or "")[:200],
                   "instance_url": instance_of(urls.get("rest") or urls.get("custom_domain") or ""),
                   "org_id": str(inner.get("organization_id") or "")[:40]}
            return {k: v for k, v in out.items() if v}
        return {}

    def _url(self, row: dict, path: str) -> str:
        return instance_of((row.get("meta") or {}).get("instance_url") or "") + path

    def validate_data(self, capability: str, payload: dict) -> dict:
        if capability == "salesforce.query":
            cursor = text(payload, "cursor", 300)
            if cursor:
                if not _CURSOR.match(cursor):
                    raise err("invalid_request", "cursor must be the next_cursor a previous salesforce.query returned.")
                return {"soql": "", "cursor": cursor}
            soql = text(payload, "soql", 20_000, required=True)
            if not soql.lower().startswith("select "):
                raise err("invalid_request", "soql must be a SOQL SELECT, e.g. SELECT Id, Name, Email FROM Lead "
                                             "WHERE CreatedDate = LAST_N_DAYS:7. Nothing is written through it.")
            if not _HAS_LIMIT.search(soql):
                soql += f" LIMIT {DEFAULT_LIMIT}"
            return {"soql": soql, "cursor": ""}
        obj = str(payload.get("object") or "Lead").strip().capitalize()
        if obj not in OBJECTS:
            raise err("invalid_request", "object must be Lead or Contact.")
        records = payload.get("records")
        if not isinstance(records, list) or not records:
            raise err("invalid_request", "records is required: 1 to 100 people, each with an email.")
        if len(records) > MAX_RECORDS:
            raise err("invalid_request", f"records holds {len(records)} rows; send at most {MAX_RECORDS} a call.")
        rows, ignored, seen = [], set(), set()
        for i, item in enumerate(records):
            props, left = record_input(item, i, obj)
            ignored.update(left)
            if props["Email"] in seen:
                raise err("invalid_request", f"records[{i}].email {props['Email']} appears twice: send each person once.")
            seen.add(props["Email"])
            rows.append(props)
        return {"object": obj, "records": rows, "_ignored": sorted(ignored)}

    def run_data(self, capability: str, row: dict, payload: dict) -> tuple[int, dict]:
        base = f"/services/data/{VERSION}"
        if capability == "salesforce.query":
            if payload["cursor"]:
                code, body = self.call(row, "GET", self._url(row, payload["cursor"]))
            else:
                code, body = self.call(row, "GET", self._url(row, f"{base}/query"), query={"q": payload["soql"]})
            return code, {**body, "_instance": instance_of((row.get("meta") or {}).get("instance_url") or "")}
        return self._upsert(row, payload, base)

    def _upsert(self, row: dict, payload: dict, base: str) -> tuple[int, dict]:
        obj, records = payload["object"], payload["records"]
        emails = ", ".join(soql_quote(r["Email"]) for r in records)
        soql = f"SELECT Id, Email FROM {obj} WHERE Email IN ({emails}) ORDER BY LastModifiedDate DESC"
        code, body = self.call(row, "GET", self._url(row, f"{base}/query"), query={"q": soql})
        if code != 200:
            return code, body
        existing: dict[str, str] = {}
        for rec in items(data(body).get("records")):
            existing.setdefault(str(rec.get("Email") or "").lower(), str(rec.get("Id") or ""))
        updates = [r for r in records if existing.get(r["Email"])]
        creates, failed = [], []
        for r in records:
            if existing.get(r["Email"]):
                continue
            if not r.get("LastName"):
                failed.append({"email": r["Email"], "error": f"Salesforce needs a last name to create a {obj}: pass last_name or name."})
                continue
            creates.append({**r, **({"Company": r.get("Company") or NO_COMPANY} if obj == "Lead" else {})})
        written: list[dict] = []
        for method, batch, action in (("PATCH", updates, "updated"), ("POST", creates, "created")):
            if not batch:
                continue
            body_out = {"allOrNone": False, "records": [{"attributes": {"type": obj},
                                                          **({"id": existing[r["Email"]]} if action == "updated" else {}),
                                                          **{k: v for k, v in r.items()}} for r in batch]}
            code, out = self.call(row, method, self._url(row, f"{base}/composite/sobjects"), body=body_out)
            if code >= 400:
                if not written:
                    return code, out
                failed += [{"email": r["Email"], "error": self.detail(out) or f"HTTP {code}"} for r in batch]
                continue
            results = data(out).get("raw") if isinstance(data(out).get("raw"), list) else []
            for r, res in zip(batch, results + [{}] * (len(batch) - len(results))):
                if isinstance(res, dict) and res.get("success"):
                    written.append({"email": r["Email"], "id": res.get("id") or existing.get(r["Email"]) or "", "action": action})
                else:
                    errors = items((res or {}).get("errors"))
                    failed.append({"email": r["Email"], "error": "; ".join(f"{e.get('message')} ({e.get('statusCode')})"
                                                                           for e in errors)[:300] or "not written"})
        return 200, {"_name": row["name"], "_layer": "provider", "_object": obj, "_written": written, "_failed": failed,
                     "_ignored": payload.get("_ignored") or [],
                     "_instance": instance_of((row.get("meta") or {}).get("instance_url") or "")}

    def classify_data(self, capability: str, body: dict) -> Outcome:
        if capability == "salesforce.query":
            return (Outcome("succeeded", billable=True) if items(data(body).get("records"))
                    else Outcome("no_match", billable=False, detail="the query returned no record"))
        if not body.get("_written"):
            first = (body.get("_failed") or [{}])[0]
            return Outcome("provider_error", billable=False, detail=f"no record was written: {first.get('error') or 'unknown'}")
        return Outcome("succeeded", billable=True)

    def normalize_data(self, capability: str, b: dict) -> dict:
        account, instance = b.get("_name") or "", b.get("_instance") or ""
        if capability == "salesforce.query":
            inner = data(b)
            records = clean(items(inner.get("records")))
            return {"account": account, "instance_url": instance, "records": records, "count": len(records),
                    "total": inner.get("totalSize", len(records)), "done": bool(inner.get("done", True)),
                    "next_cursor": inner.get("nextRecordsUrl") or ""}
        obj, written = b.get("_object") or "Lead", b.get("_written") or []
        rows = [{**w, "url": f"{instance}/lightning/r/{obj}/{w['id']}/view" if instance and w.get("id") else ""} for w in written]
        return {"account": account, "object": obj, "count": len(rows),
                "created": sum(1 for w in rows if w["action"] == "created"),
                "updated": sum(1 for w in rows if w["action"] == "updated"),
                "records": rows, "failed": b.get("_failed") or [], "ignored_fields": b.get("_ignored") or []}
