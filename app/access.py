"""Who in a team may use what (team access, app/team.py)."""

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .errors import err
from .models import ApiRun, DataTable, OrganizationMembership, OrganizationResource, TeamAllocation

ACCOUNT, LIST = "account", "list"
ACCOUNT_KINDS = {"inbox": "mailbox", "gmail_account": "Gmail account",
                 "outlook_account": "Microsoft mailbox", "linkedin_account": "LinkedIn account",
                 "instagram_account": "Instagram account", "whatsapp_account": "WhatsApp account"}
ACCOUNT_PROVIDERS = ("agentmail", "unipile", "googlemail", "outlook")
ADMIN_ROLES = ("owner", "admin")
_ACTOR, _ROLES = "actor_user_id", "actor_roles"



def set_actor(db: Session, user_id: str | None) -> None:
    db.info[_ACTOR] = user_id or None
    db.info.pop(_ROLES, None)


def actor(db: Session) -> str | None:
    return db.info.get(_ACTOR)


def member(db: Session, organization_id: str) -> str | None:
    """The acting person's id when the rules above bind them in this
    workspace: a member, or someone who is no longer in it (who then holds
    nothing). None for an admin, the owner, or nobody in particular."""
    uid = db.info.get(_ACTOR)
    if not uid:
        return None
    roles = db.info.setdefault(_ROLES, {})
    if organization_id not in roles:
        row = db.query(OrganizationMembership.role).filter_by(organization_id=organization_id, user_id=uid).first()
        roles[organization_id] = row[0] if row else None
    return None if roles[organization_id] in ADMIN_ROLES else uid



def holders(db: Session, kind: str, ref_ids) -> dict[str, list[str]]:
    """ref_id -> the user ids it is allocated to."""
    out: dict[str, list[str]] = {}
    ids = list(ref_ids)
    if not ids:
        return out
    for ref, uid in (db.query(TeamAllocation.ref_id, TeamAllocation.user_id)
                     .filter(TeamAllocation.kind == kind, TeamAllocation.ref_id.in_(ids))
                     .order_by(TeamAllocation.created_at)):
        out.setdefault(ref, []).append(uid)
    return out


def held(db: Session, organization_id: str, user_id: str, kind: str) -> set[str]:
    return {r for (r,) in db.query(TeamAllocation.ref_id).filter_by(
        organization_id=organization_id, user_id=user_id, kind=kind)}


def allocate(db: Session, organization_id: str, kind: str, ref_id: str, user_id: str,
             by: str | None = None) -> None:
    """Idempotent. The caller commits."""
    if db.query(TeamAllocation.id).filter_by(kind=kind, ref_id=ref_id, user_id=user_id).first() is None:
        db.add(TeamAllocation(organization_id=organization_id, kind=kind, ref_id=ref_id, user_id=user_id,
                              created_by_user_id=by))


def forget(db: Session, kind: str, ref_id: str) -> None:
    """The thing is gone: so are its allocations. The caller commits."""
    db.query(TeamAllocation).filter_by(kind=kind, ref_id=ref_id).delete(synchronize_session=False)


def forget_user(db: Session, organization_id: str, user_id: str) -> None:
    db.query(TeamAllocation).filter_by(organization_id=organization_id, user_id=user_id) \
        .delete(synchronize_session=False)



def account_ids(db: Session, organization_id: str) -> set[str] | None:
    """The registry rows the acting person may use; None when all of them."""
    me = member(db, organization_id)
    return None if me is None else held(db, organization_id, me, ACCOUNT)


def may_use_account(db: Session, row: OrganizationResource) -> bool:
    if row.kind not in ACCOUNT_KINDS:
        return True
    allowed = account_ids(db, row.organization_id)
    return allowed is None or row.id in allowed


def require_account(db: Session, row: OrganizationResource) -> None:
    if not may_use_account(db, row):
        raise err("forbidden", f"The {ACCOUNT_KINDS[row.kind]} \"{row.name}\" is not allocated to you. Ask an admin "
                               "of this workspace to allocate it to you (dashboard, Settings, Team).")


def connected(db: Session, row: OrganizationResource) -> None:
    """A mailbox or account just created or connected: it is its maker's. The
    caller commits."""
    uid = actor(db)
    if uid and row.kind in ACCOUNT_KINDS:
        allocate(db, row.organization_id, ACCOUNT, row.id, uid, by=uid)


def withheld(db: Session, organization_id: str, provider: str, kind: str) -> int:
    """How many accounts of this kind the workspace has that the acting person
    may not use: what turns "none connected" into "none allocated to you"."""
    allowed = account_ids(db, organization_id)
    if allowed is None or kind not in ACCOUNT_KINDS:
        return 0
    ids = [i for (i,) in db.query(OrganizationResource.id).filter_by(
        organization_id=organization_id, provider=provider, kind=kind)]
    return sum(1 for i in ids if i not in allowed)



def hidden_lists(db: Session, organization_id: str) -> set[str]:
    """Table ids restricted to people other than the acting person."""
    me = member(db, organization_id)
    if me is None:
        return set()
    restricted: dict[str, set[str]] = {}
    for ref, uid in db.query(TeamAllocation.ref_id, TeamAllocation.user_id).filter_by(
            organization_id=organization_id, kind=LIST):
        restricted.setdefault(ref, set()).add(uid)
    return {ref for ref, users in restricted.items() if me not in users}


def require_list(db: Session, table: DataTable) -> None:
    if table.id in hidden_lists(db, table.organization_id):
        raise err("forbidden", f"The list '{table.name}' is restricted to other people in this workspace. "
                               "Ask an admin to add you to it (dashboard, Settings, Team).")



def run_condition(db: Session, organization_id: str):
    """None, or the SQL condition on ApiRun for the runs a member may read:
    everything but the runs other people made on a mailbox or an account."""
    me = member(db, organization_id)
    if me is None:
        return None
    return or_(ApiRun.provider.is_(None), ApiRun.provider.notin_(ACCOUNT_PROVIDERS), ApiRun.acting_user_id == me)


def may_read_run(db: Session, run: ApiRun) -> bool:
    me = member(db, run.organization_id)
    return me is None or run.provider not in ACCOUNT_PROVIDERS or run.acting_user_id == me


def on_account(capability: str | None) -> bool:
    """Whether a capability acts on one mailbox or connected account."""
    from .catalog import CAPABILITIES
    offers = (CAPABILITIES.get(capability or "") or {}).get("offers", [])
    return any(o.get("provider") in ACCOUNT_PROVIDERS for o in offers)


def may_read_watch(db: Session, watch) -> bool:
    """A saved query on a mailbox or an account answers with its messages: a
    member reads the ones they saved."""
    me = member(db, watch.organization_id)
    return me is None or not on_account(watch.capability) or watch.created_by_user_id == me


def event_filter(db: Session, organization_id: str):
    """None, or a predicate on an event's data: a member reads the events of
    the mailboxes and accounts they hold, and the ones tied to no account."""
    allowed = account_ids(db, organization_id)
    if allowed is None:
        return None
    mine = {str(x).lower() for (x,) in db.query(OrganizationResource.external_id)
            .filter(OrganizationResource.id.in_(allowed))} if allowed else set()

    def visible(data: dict) -> bool:
        ref = (data or {}).get("inbox_id") or (data or {}).get("account_id")
        return not ref or str(ref).lower() in mine
    return visible
