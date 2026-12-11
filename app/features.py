"""Workspace features."""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .errors import err
from .models import WorkspaceFeature

FEATURES = {
    "tables": ("Workspace tables: lists every agent on the workspace shares between sessions, a suppression "
               "list and a repeat-send guard on every send, and saved enrichments answered for free. "
               "https://www.routergrowth.com/docs/api/tables"),
}
TABLES_OFF = (
    "Tables are off for this workspace, so nothing was run. Turn them on with POST /v1/features "
    '{"tables": true}, `routergrowth features --enable tables`, or the dashboard; '
    "see https://www.routergrowth.com/docs/api/tables.")
TABLES_ALWAYS_ON = ("Tables are on for every workspace and cannot be turned off. To stop blocking a second first "
                    'message, POST /v1/outbound-guard {"repeat_touch_days": 0}; to let one send through, pass '
                    "allow_repeat. See https://www.routergrowth.com/docs/api/tables.")
ALWAYS_ON = frozenset({"tables"})


def enabled(db: Session, org_id: str, feature: str) -> bool:
    if feature in ALWAYS_ON:
        return True
    return db.query(WorkspaceFeature.id).filter_by(organization_id=org_id, feature=feature).first() is not None


def require(db: Session, org_id: str, feature: str = "tables") -> None:
    if not enabled(db, org_id, feature):
        raise err("forbidden", TABLES_OFF if feature == "tables" else f"The {feature} feature is off for this workspace.")


def listing(db: Session, org_id: str) -> dict:
    rows = {r.feature: r for r in db.query(WorkspaceFeature).filter_by(organization_id=org_id)}
    return {name: {"enabled": name in ALWAYS_ON or name in rows, "description": about,
                   "enabled_at": rows[name].enabled_at.isoformat() if name in rows else None}
            for name, about in FEATURES.items()}


def set_feature(db: Session, org_id: str, feature: str, on: bool, *, by: str | None = None) -> dict:
    if feature not in FEATURES:
        raise err("invalid_request", f"Unknown feature '{feature}'. One of: {', '.join(FEATURES)}.")
    if feature in ALWAYS_ON:
        if not on:
            raise err("invalid_request", TABLES_ALWAYS_ON if feature == "tables" else f"The {feature} feature is always on.")
        return {**listing(db, org_id), "note": "Tables are on for every workspace."}
    row = db.query(WorkspaceFeature).filter_by(organization_id=org_id, feature=feature).first()
    if on and row is None:
        db.add(WorkspaceFeature(organization_id=org_id, feature=feature, enabled_by=by))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    elif not on and row is not None:
        db.delete(row)
        db.commit()
    return listing(db, org_id)
