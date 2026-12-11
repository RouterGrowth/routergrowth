"""Reserved providers: capabilities only some workspaces may run."""

from sqlalchemy.orm import Session

from . import plans
from .catalog import CAPABILITIES, PROVIDERS
from .errors import err
from .models import Organization, OrganizationMembership, User

RESERVED_PLAN = "scale"


def reserved_providers(capability: str) -> list[str]:
    offers = (CAPABILITIES.get(capability) or {}).get("offers", [])
    return [o["provider"] for o in offers if (PROVIDERS.get(o["provider"]) or {}).get("reserved")]


def is_reserved(capability: str) -> bool:
    """Every provider behind the capability is reserved."""
    offers = (CAPABILITIES.get(capability) or {}).get("offers", [])
    return bool(offers) and len(reserved_providers(capability)) == len(offers)


def _admin_member(db: Session, org_id: str) -> bool:
    from .api.admin import admin_emails
    emails = admin_emails()
    if not emails:
        return False
    rows = (db.query(User.email).join(OrganizationMembership, OrganizationMembership.user_id == User.id)
            .filter(OrganizationMembership.organization_id == org_id, OrganizationMembership.role == "owner").all())
    return any((e or "").lower() in emails for (e,) in rows)


def allowed(db: Session, org_id: str) -> bool:
    org = db.get(Organization, org_id)
    if org is None:
        return False
    plan = plans.current(org)
    return (plan is not None and plan.key == RESERVED_PLAN) or _admin_member(db, org_id)


def require(db: Session, org_id: str, capability: str) -> None:
    if not is_reserved(capability) or allowed(db, org_id):
        return
    names = ", ".join(sorted({(PROVIDERS.get(p) or {}).get("name", p) for p in reserved_providers(capability)}))
    raise err("forbidden",
              f"{capability} runs on {names}, which is reserved for workspaces on the Scale plan. "
              f"Choose it at https://www.routergrowth.com/dashboard#/billing; "
              f"nothing was run or charged.")
