"""The internal CRM is hosted only. The operators' own workspaces are found by
ADMIN_EMAILS, so billing sweeps can leave them alone."""


from sqlalchemy import func
from sqlalchemy.orm import Session

from .models import OrganizationMembership, User
from .success import _operator_emails


def _admin_orgs(db: Session) -> set[str]:
    emails = _operator_emails()
    if not emails:
        return set()
    return {org for (org,) in db.query(OrganizationMembership.organization_id)
            .join(User, User.id == OrganizationMembership.user_id)
            .filter(func.lower(User.email).in_(emails))}
