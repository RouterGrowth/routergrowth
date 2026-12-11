"""contact.decision_maker without one provider that does it all (2026-12-08):
find who holds the role, then find their email, cheapest first, on providers
already wired."""

import time

from ..catalog import CAPABILITIES, PROVIDERS
from ..errors import ApiError
from .apollo import _DM_ROLES, _dm_rank, _dm_role
from .base import RawProviderResponse

CAP = "contact.decision_maker"
SOURCE = "icypeas"
SOURCE_ROWS = 25
PEOPLE_TRIED = 2
NO_ADAPTER = {"peopledatalabs", "zerobounce", "neverbounce"}


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower().lstrip("@")
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _adapter(provider: str, capability: str):
    from . import get_adapter
    return get_adapter(provider, capability)


def providers(capability: str) -> list[str]:
    """The providers the router would use for a lookup right now, cheapest first."""
    from ..routing import rank
    try:
        order = [c.provider for c in rank(capability, "cheapest", None)]
    except ApiError:
        return []
    return [p for p in order if p not in NO_ADAPTER]


def finders() -> list[str]:
    return providers("contact.find")


def verifiers() -> list[str]:
    return providers("contact.verify")


def _apollo_spent(context: dict | None) -> bool:
    """Apollo's monthly credits are spent: overage costs more than the call sells for."""
    from .. import provider_budget
    db = getattr((context or {}).get("resources"), "db", None)
    return db is not None and provider_budget.exhausted(db, "apollo")


def _offers(capability: str) -> list[int]:
    return [o["price_micro"] for o in CAPABILITIES[capability]["offers"]
            if o["provider"] not in NO_ADAPTER and PROVIDERS[o["provider"]].get("status") != "planned"]


def source_price_micro(rows: int) -> int:
    from .icypeas import PRICING
    p = PRICING["people.search"]
    return p["base"] + p["per_result"] * rows


def quote_micro() -> int:
    """A full page of rows, the dearest finder and the dearest verifier that could answer."""
    return (source_price_micro(SOURCE_ROWS) + max(_offers("contact.find"), default=0)
            + max(_offers("contact.verify"), default=0))


def _names(row: dict) -> tuple[str, str]:
    first, last = str(row.get("first_name") or "").strip(), str(row.get("last_name") or "").strip()
    if not (first and last):
        parts = str(row.get("name") or "").split()
        if len(parts) >= 2:
            first, last = parts[0], " ".join(parts[1:])
    return first, last


def holders(role: str, domain: str, rows: list) -> list[dict]:
    """The people who hold the role at the asked domain, most senior first. A row the database
    places at another domain is dropped; one without a domain is kept (the search asked for it)."""
    kept = []
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or not all(_names(row)):
            continue
        at = _clean_domain(row.get("company_domain") or "")
        rank = _dm_rank(role, row.get("current_title"))
        if rank is None or (at and at != domain and not at.endswith("." + domain)):
            continue
        kept.append((rank, i, row))
    return [row for _, _, row in sorted(kept, key=lambda x: (x[0], x[1]))]


def _cost(adapter, capability: str, payload: dict, response) -> int:
    c, _ = adapter.cost(capability, payload, response) if hasattr(adapter, "cost") else (0, None)
    return c or 0


def _verdict(email: str, out: dict) -> str:
    """valid, invalid, or "" when no verifier decides. Adds what the verifiers cost and charge to out."""
    ask = {"email": email}
    for slug in verifiers():
        v = _adapter(slug, "contact.verify")
        try:
            v.validate_input("contact.verify", ask)
            r = v.execute("contact.verify", ask, None)
            o = v.classify("contact.verify", r)
        except ApiError:
            continue
        out["_cost_micro"] += _cost(v, "contact.verify", ask, r)
        status = str(v.normalize("contact.verify", r).get("status") or "").lower() if o.kind == "succeeded" else ""
        verdict = "valid" if status in ("valid", "deliverable") else "invalid" if status == "invalid" else ""
        out["steps"].append({"step": "verify", "provider": slug, "outcome": verdict or o.kind})
        if verdict:
            out["_price_micro"] += v.quote("contact.verify", ask).price_micro
            return verdict
    return ""


def _settle(email: str, status: str, out: dict) -> str:
    """The status the email ends with: valid as found, else what the verifiers say ("" = drop it)."""
    if str(status).lower() == "valid":
        return "valid"
    verdict = _verdict(email, out)
    return {"valid": "valid", "invalid": ""}.get(verdict, "risky")


def _apollo_lookup(payload: dict, out: dict, context: dict | None) -> dict | None:
    """Step 5: Apollo's own search and one reveal. None when it is not available or finds no email."""
    from . import is_live
    from .apollo import PRICING, ApolloAdapter
    if not is_live("apollo", "people.search") or _apollo_spent(context):
        return None
    a = ApolloAdapter(0)
    try:
        r = a.execute(CAP, payload, None)
        o = a.classify(CAP, r)
    except ApiError:
        return None
    out["_cost_micro"] += _cost(a, CAP, payload, r)
    out["steps"].append({"step": "apollo lookup", "provider": "apollo", "outcome": o.kind})
    if o.kind != "succeeded":
        return None
    hit = a.normalize(CAP, r)
    return {"email": hit["email"], "status": hit["status"], "mx_provider": "", "email_provider": "apollo",
            "price_micro": PRICING["people.search"]["per_result"],
            "person": {"first_name": hit["person"]["first_name"], "last_name": hit["person"]["last_name"],
                       "current_title": hit["person"]["position"], "linkedin_url": hit["person"]["linkedin_url"],
                       "current_company": hit["company"]["name"]}}


def run(payload: dict, context: dict | None = None) -> RawProviderResponse:
    started = time.monotonic()
    took = lambda: int((time.monotonic() - started) * 1000)
    role, domain = _dm_role(payload), _clean_domain(payload["company_domain"])
    out = {"_role": role, "_asked_domain": domain, "_cost_micro": 0, "_price_micro": 0, "steps": [],
           "role_holders": 0, "email": ""}

    from ..config import get_settings
    from . import is_live
    if get_settings().enable_live_providers and not is_live(SOURCE, "people.search"):
        return RawProviderResponse(502, {**out, "error": "the lead database is not available"}, took())
    src = _adapter(SOURCE, "people.search")
    ask = {"titles": list(_DM_ROLES[role]["titles"]), "company_domains": [domain], "limit": SOURCE_ROWS}
    try:
        src.validate_input("people.search", ask)
        found = src.execute("people.search", ask, None)
        outcome = src.classify("people.search", found)
    except ApiError as e:
        return RawProviderResponse(502, {**out, "error": f"people lookup refused: {e.message}"[:200]}, took())
    out["_cost_micro"] += _cost(src, "people.search", ask, found)
    out["steps"].append({"step": "people", "provider": SOURCE, "outcome": outcome.kind})
    if outcome.kind not in ("succeeded", "no_match"):
        return RawProviderResponse(408 if outcome.kind == "provider_timeout" else 502,
                                   {**out, "error": f"people lookup failed: {outcome.detail}"[:200]}, took())
    rows = (src.normalize("people.search", found).get("people") or []) if outcome.kind == "succeeded" else []
    out["_price_micro"] = source_price_micro(len(rows)) if rows else 0
    people = holders(role, domain, rows)
    out["role_holders"] = len(people)

    def answer(hit: dict) -> RawProviderResponse:
        out["_price_micro"] += hit["price_micro"]
        return RawProviderResponse(200, {**out, **{k: v for k, v in hit.items() if k != "price_micro"}}, took())

    unsure = None
    order = [slug for slug in finders() if slug != "apollo" or not _apollo_spent(context)]
    for person in people[:PEOPLE_TRIED]:
        first, last = _names(person)
        lookup = {"first_name": first, "last_name": last, "company_domain": domain}
        for slug in order:
            finder = _adapter(slug, "contact.find")
            try:
                finder.validate_input("contact.find", lookup)
                r = finder.execute("contact.find", lookup, None)
                o = finder.classify("contact.find", r)
            except ApiError:
                continue
            out["_cost_micro"] += _cost(finder, "contact.find", lookup, r)
            out["steps"].append({"step": "email", "provider": slug, "person": f"{first} {last}", "outcome": o.kind})
            hit = finder.normalize("contact.find", r) if o.kind == "succeeded" else {}
            if not hit.get("email"):
                continue
            email = str(hit["email"]).lower()
            status = _settle(email, hit.get("status") or "", out)
            found_one = {"email": email, "status": status, "mx_provider": hit.get("mx_provider") or "",
                         "email_provider": slug, "person": person,
                         "price_micro": finder.quote("contact.find", lookup).price_micro}
            if status == "valid":
                return answer(found_one)
            if status == "risky" and unsure is None:
                unsure = found_one
    if unsure is None or not people:
        last_resort = _apollo_lookup(payload, out, context)
        if last_resort:
            out["role_holders"] = max(out["role_holders"], 1)
            last_resort["status"] = _settle(last_resort["email"], last_resort["status"], out)
            if last_resort["status"] == "valid" or (last_resort["status"] == "risky" and unsure is None):
                return answer(last_resort)
    if unsure is not None:
        return answer(unsure)
    return RawProviderResponse(200, out, took())


def normalize(body: dict) -> dict:
    person = body.get("person") or {}
    first, last = _names(person)
    return {
        "email": body.get("email") or "",
        "status": (body.get("status") or "unknown") if body.get("email") else "",
        "role": body.get("_role") or "",
        "person": {"first_name": first, "last_name": last, "full_name": " ".join(x for x in (first, last) if x),
                   "position": person.get("current_title") or "", "linkedin_url": person.get("linkedin_url") or ""},
        "company": {"domain": body.get("_asked_domain") or "", "name": person.get("current_company") or ""},
        "mx_provider": body.get("mx_provider") or "",
        "found_by": [s["provider"] for s in body.get("steps") or [] if s.get("outcome") in ("succeeded", "valid")],
    }
