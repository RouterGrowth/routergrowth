"""Team access: several people in one workspace."""

import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import access, emailer, verification
from .config import get_settings
from .errors import ApiError, err
from .models import (ApiKey, DashboardSession, DataTable, OAuthAuthorizationCode, OAuthToken, Organization,
                     OrganizationMembership, OrganizationResource, TeamInvite, User)
from .security import (AuthContext, generate_session_token, hash_api_key, hash_password, require_session,
                       session_or_own_app_user)

OWNER, ADMIN, MEMBER = "owner", "admin", "member"
ADMIN_ROLES = (OWNER, ADMIN)
INVITABLE = (ADMIN, MEMBER)
INVITE_DAYS = 14
INVITES_PER_DAY = 30
SESSION_DAYS = 30
TOKEN_PREFIX = "rginv_"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return _aware(dt).isoformat() if dt else None



def membership(db: Session, organization_id: str, user_id: str | None) -> OrganizationMembership | None:
    if not user_id:
        return None
    return db.query(OrganizationMembership).filter_by(organization_id=organization_id, user_id=user_id).first()


def role_of(db: Session, organization_id: str, user_id: str | None) -> str | None:
    m = membership(db, organization_id, user_id)
    return m.role if m else None


def caller_user_id(auth: AuthContext) -> str | None:
    """The person behind the credential, or None for a key nobody signed for."""
    if auth.session is not None:
        return auth.session.user_id
    if auth.oauth_token is not None:
        return auth.oauth_token.user_id
    if auth.api_key is not None:
        return auth.api_key.created_by_user_id
    return None


def caller_role(db: Session, auth: AuthContext) -> str | None:
    uid = caller_user_id(auth)
    if uid is None:
        return ADMIN if auth.api_key is not None else None
    return role_of(db, auth.organization.id, uid)


def is_admin(db: Session, auth: AuthContext) -> bool:
    return caller_role(db, auth) in ADMIN_ROLES


def require_admin(db: Session, auth: AuthContext, action: str) -> None:
    if not is_admin(db, auth):
        raise err("forbidden", f"{action} is for this workspace's admins. Ask an admin of "
                               f"{auth.organization.name} to do it, or to make you an admin.")



def landing(db: Session, user: User) -> OrganizationMembership | None:
    """The workspace a sign-in opens: the one the person last worked in (their
    newest session) while they still belong to it, else their newest membership."""
    last = (db.query(DashboardSession.organization_id).filter_by(user_id=user.id)
            .order_by(DashboardSession.created_at.desc()).first())
    if last is not None:
        m = membership(db, last[0], user.id)
        if m is not None:
            return m
    return (db.query(OrganizationMembership).filter_by(user_id=user.id)
            .order_by(OrganizationMembership.created_at.desc()).first())


def _pending(db: Session):
    return db.query(TeamInvite).filter(TeamInvite.accepted_at.is_(None), TeamInvite.declined_at.is_(None),
                                       TeamInvite.revoked_at.is_(None), TeamInvite.expires_at > _now())


def _open(inv: TeamInvite | None) -> bool:
    return (inv is not None and inv.accepted_at is None and inv.declined_at is None
            and inv.revoked_at is None and _aware(inv.expires_at) > _now())


def has_pending_invite(db: Session, email: str) -> bool:
    return _pending(db).filter(TeamInvite.email == email.strip().lower()).first() is not None


def join_invited(db: Session, user: User) -> OrganizationMembership | None:
    """A first sign-in that proved the inbox (an emailed code, Google, GitHub)
    while an invite to this address is pending: join the newest invited
    workspace instead of creating one. The caller commits."""
    inv = _pending(db).filter(TeamInvite.email == user.email.lower()).order_by(TeamInvite.created_at.desc()).first()
    return _join(db, inv, user) if inv else None


def _join(db: Session, inv: TeamInvite, user: User) -> OrganizationMembership:
    now = _now()
    m = membership(db, inv.organization_id, user.id)
    if m is None:
        m = OrganizationMembership(organization_id=inv.organization_id, user_id=user.id, role=inv.role)
        db.add(m)
        db.flush()
    for other in _pending(db).filter(TeamInvite.organization_id == inv.organization_id,
                                     TeamInvite.email == inv.email).all():
        other.accepted_at = now
    inv.accepted_at = now
    return m


def _new_session(db: Session, user_id: str, organization_id: str) -> str:
    token = generate_session_token()
    db.add(DashboardSession(user_id=user_id, organization_id=organization_id, token_hash=hash_api_key(token),
                            expires_at=_now() + timedelta(days=SESSION_DAYS)))
    return token


def _signed_in(token: str, org: Organization, role: str) -> dict:
    return {"session_token": token, "organization": {"id": org.id, "name": org.name}, "role": role,
            "note": f"Dashboard session for {org.name}, valid {SESSION_DAYS} days."}



def team(db: Session, auth: AuthContext) -> dict:
    org = auth.organization
    viewer = caller_user_id(auth)
    members = (db.query(OrganizationMembership, User).join(User, User.id == OrganizationMembership.user_id)
               .filter(OrganizationMembership.organization_id == org.id)
               .order_by(OrganizationMembership.created_at).all())
    emails = {u.id: u.email for _, u in members}
    invites = _pending(db).filter(TeamInvite.organization_id == org.id).order_by(TeamInvite.created_at.desc()).all()
    return {
        "organization": {"id": org.id, "name": org.name},
        "your_role": caller_role(db, auth),
        "can_manage": is_admin(db, auth),
        "members": [{"user_id": u.id, "email": u.email, "name": u.email.partition("@")[0], "role": m.role,
                     "joined_at": _iso(m.created_at), "you": u.id == viewer} for m, u in members],
        "invites": [{"id": i.id, "email": i.email, "role": i.role, "invited_at": _iso(i.created_at),
                     "expires_at": _iso(i.expires_at), "invited_by": emails.get(i.invited_by_user_id)}
                    for i in invites],
        "roles": {OWNER: "Created the workspace. An admin who cannot be removed.",
                  ADMIN: "Invites and removes people, allocates mailboxes, accounts and lists, and handles "
                         "billing: top-ups, plan, auto top-up, spend guard, invoices.",
                  MEMBER: "Runs calls, uses the mailboxes and accounts allocated to them (or connected by them) "
                          "and the team's lists, makes their own API keys and connects apps. No billing, no "
                          "team changes."},
    }


def _normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    local, _, domain = email.partition("@")
    if not local or "." not in domain or len(email) > 254 or any(c.isspace() for c in email):
        raise err("invalid_request", "Give a valid email address.")
    return email


def _admin_session_user(db: Session, auth: AuthContext, action: str) -> User:
    """Team changes need a signed-in admin (the dashboard, or RouterGrowth's own app):
    a key that could add people would let a leaked key invite its holder in."""
    user_id = session_or_own_app_user(auth, action)
    require_admin(db, auth, action)
    return db.get(User, user_id)


def invite(db: Session, auth: AuthContext, email: str, role: str = MEMBER) -> dict:
    inviter = _admin_session_user(db, auth, "Inviting people")
    org = auth.organization
    if org.provisioned_by_org_id:
        raise err("forbidden", "This workspace is managed by the product that created it; invite people there.")
    if inviter is None or inviter.email_unverified_at is not None:
        raise err("email_unverified", "Verify your email before inviting people: use the banner at the top of "
                                      "the dashboard.")
    if role not in INVITABLE:
        raise err("invalid_request", f"role is one of: {', '.join(INVITABLE)}.")
    email = _normalize_email(email)
    existing = db.query(User).filter(func.lower(User.email) == email).first()
    if existing is not None and membership(db, org.id, existing.id) is not None:
        raise err("conflict", f"{email} is already in this workspace.")
    now = _now()
    sent_today = (db.query(func.count(TeamInvite.id))
                  .filter(TeamInvite.organization_id == org.id, TeamInvite.created_at >= now - timedelta(days=1))
                  .scalar())
    if sent_today >= INVITES_PER_DAY:
        raise err("rate_limited", f"This workspace sent {INVITES_PER_DAY} invites in the last 24 hours. "
                                  "Try again tomorrow, or write to hello@routergrowth.com for more.")
    for old in _pending(db).filter(TeamInvite.organization_id == org.id, TeamInvite.email == email).all():
        old.revoked_at = now
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    inv = TeamInvite(organization_id=org.id, email=email, role=role, token_hash=hash_api_key(raw),
                     invited_by_user_id=inviter.id, expires_at=now + timedelta(days=INVITE_DAYS))
    db.add(inv)
    db.commit()
    settings = get_settings()
    link = f"{settings.public_web_url.rstrip('/')}/dashboard#invite={raw}"
    out = {"id": inv.id, "email": email, "role": role, "expires_at": _iso(inv.expires_at)}
    if settings.resend_api_key:
        try:
            emailer.send_team_invite(email, inviter.email, org.name, role, link, INVITE_DAYS)
        except ApiError:
            out["delivery"] = "failed"
            out["note"] = "The invite is saved but its email did not go out. Use Resend to try again."
            return out
        out["delivery"] = "sent"
        return out
    if settings.app_env == "production":
        raise err("email_not_configured", "Invites need email, which is not enabled on this environment.")
    out["delivery"] = "not_sent"
    out["dev_link"] = link
    out["note"] = "Development environment without email configured; this field never appears in production."
    return out


def revoke_invite(db: Session, auth: AuthContext, invite_id: str) -> dict:
    _admin_session_user(db, auth, "Cancelling an invite")
    inv = db.get(TeamInvite, invite_id)
    if inv is None or inv.organization_id != auth.organization.id or not _open(inv):
        raise err("not_found", "No open invite with that id in this workspace.")
    inv.revoked_at = _now()
    db.commit()
    return {"id": inv.id, "revoked": True}


def set_role(db: Session, auth: AuthContext, user_id: str, role: str) -> dict:
    _admin_session_user(db, auth, "Changing someone's role")
    if role not in INVITABLE:
        raise err("invalid_request", f"role is one of: {', '.join(INVITABLE)}.")
    m = membership(db, auth.organization.id, user_id)
    if m is None:
        raise err("not_found", "That person is not in this workspace.")
    if m.role == OWNER:
        raise err("forbidden", "The owner's role does not change.")
    m.role = role
    db.commit()
    return {"user_id": user_id, "role": role}


def _revoke_access(db: Session, organization_id: str, user_id: str) -> None:
    now = _now()
    db.query(DashboardSession).filter_by(organization_id=organization_id, user_id=user_id) \
        .update({"revoked_at": now}, synchronize_session=False)
    db.query(OAuthToken).filter_by(organization_id=organization_id, user_id=user_id) \
        .update({"revoked_at": now}, synchronize_session=False)
    db.query(OAuthAuthorizationCode).filter_by(organization_id=organization_id, user_id=user_id) \
        .delete(synchronize_session=False)
    db.query(ApiKey).filter(ApiKey.organization_id == organization_id, ApiKey.created_by_user_id == user_id,
                            ApiKey.revoked_at.is_(None)).update({"revoked_at": now}, synchronize_session=False)
    access.forget_user(db, organization_id, user_id)


def remove(db: Session, auth: AuthContext, user_id: str) -> dict:
    """An admin removes someone, or a member leaves. The owner stays."""
    me = session_or_own_app_user(auth, "Removing someone from the workspace")
    org = auth.organization
    m = membership(db, org.id, user_id)
    if m is None:
        raise err("not_found", "That person is not in this workspace.")
    if m.role == OWNER:
        raise err("forbidden", "The owner cannot be removed or leave. Write to hello@routergrowth.com to "
                               "hand the workspace to someone else.")
    if user_id != me:
        require_admin(db, auth, "Removing people")
    db.delete(m)
    db.flush()
    _revoke_access(db, org.id, user_id)
    out = {"user_id": user_id, "removed": True}
    if user_id == me and auth.session is None:
        out["signed_out"] = True
    elif user_id == me:
        user = db.get(User, me)
        nxt = landing(db, user) if user else None
        if nxt is not None:
            other = db.get(Organization, nxt.organization_id)
            out.update(_signed_in(_new_session(db, me, other.id), other, nxt.role))
        else:
            out["signed_out"] = True
    db.commit()
    return out



ACCESS_RULES = {
    "accounts": "A member uses a mailbox or a connected account only when it is allocated to them, or when they "
                "connected it themselves. With nobody ticked, only admins use it.",
    "lists": "Every list is open to the whole team until you tick people: then only they, and admins, see and "
             "change it.",
}


def access_overview(db: Session, auth: AuthContext) -> dict:
    """Every list, mailbox and connected account of the workspace with the
    people it is allocated to. Admins."""
    require_admin(db, auth, "Seeing who can use what")
    org = auth.organization
    people = (db.query(OrganizationMembership, User).join(User, User.id == OrganizationMembership.user_id)
              .filter(OrganizationMembership.organization_id == org.id)
              .order_by(OrganizationMembership.created_at).all())
    accounts = (db.query(OrganizationResource)
                .filter(OrganizationResource.organization_id == org.id,
                        OrganizationResource.kind.in_(list(access.ACCOUNT_KINDS)))
                .order_by(OrganizationResource.kind, OrganizationResource.name).all())
    lists = (db.query(DataTable).filter_by(organization_id=org.id).order_by(DataTable.updated_at.desc()).all())
    held_accounts = access.holders(db, access.ACCOUNT, [a.id for a in accounts])
    held_lists = access.holders(db, access.LIST, [t.id for t in lists])

    def account(a: OrganizationResource) -> dict:
        meta = a.meta or {}
        return {"id": a.id, "kind": a.kind, "type": access.ACCOUNT_KINDS[a.kind], "name": a.name,
                "detail": str(meta.get("username") or meta.get("email") or meta.get("display_name") or ""),
                "pending": str(a.external_id).startswith("pending:"),
                "allocated_to": held_accounts.get(a.id, [])}

    return {"members": [{"user_id": u.id, "email": u.email, "role": m.role} for m, u in people],
            "accounts": [account(a) for a in accounts],
            "lists": [{"id": t.id, "name": t.name, "title": t.title, "rows": t.row_count,
                       "allocated_to": held_lists.get(t.id, [])} for t in lists],
            "rules": ACCESS_RULES}


def set_access(db: Session, auth: AuthContext, kind: str, ref_id: str, user_ids: list[str]) -> dict:
    """Allocate one list, mailbox or account to exactly these people (an empty
    list clears it). Admins, from a dashboard session."""
    admin = _admin_session_user(db, auth, "Allocating lists, mailboxes and accounts")
    org = auth.organization
    if kind == access.ACCOUNT:
        thing = db.get(OrganizationResource, ref_id)
        ok = thing is not None and thing.organization_id == org.id and thing.kind in access.ACCOUNT_KINDS
        label = f"{access.ACCOUNT_KINDS[thing.kind]} \"{thing.name}\"" if ok else ""
    elif kind == access.LIST:
        thing = db.get(DataTable, ref_id)
        ok = thing is not None and thing.organization_id == org.id
        label = f"list '{thing.name}'" if ok else ""
    else:
        raise err("invalid_request", "kind is account (a mailbox or a connected account) or list.")
    if not ok:
        raise err("not_found", f"No {kind} with that id in this workspace.")
    wanted = list(dict.fromkeys(str(u) for u in (user_ids or [])))
    roles = dict(db.query(OrganizationMembership.user_id, OrganizationMembership.role).filter_by(organization_id=org.id))
    strangers = [u for u in wanted if u not in roles]
    if strangers:
        raise err("invalid_request", f"Not in this workspace: {', '.join(strangers[:5])}. GET /v1/team lists the people.")
    if kind == access.LIST:
        wanted = [u for u in wanted if roles.get(u) not in ADMIN_ROLES]
    current = set(access.holders(db, kind, [ref_id]).get(ref_id, []))
    dropped = [u for u in current - set(wanted) if roles.get(u) not in ADMIN_ROLES]
    if dropped:
        db.query(access.TeamAllocation).filter(
            access.TeamAllocation.kind == kind, access.TeamAllocation.ref_id == ref_id,
            access.TeamAllocation.user_id.in_(dropped)).delete(synchronize_session=False)
    for uid in wanted:
        if uid not in current:
            access.allocate(db, org.id, kind, ref_id, uid, by=admin.id if admin else None)
    db.commit()
    members = [u for u in wanted if roles.get(u) not in ADMIN_ROLES]
    if kind == access.ACCOUNT:
        note = (f"The {label} is now used by the people listed, and by admins." if members
                else f"No member holds the {label}: only admins use it.")
    else:
        note = (f"The {label} is now restricted to the people listed, and admins." if members
                else f"The {label} is open to the whole team again.")
    return {"kind": kind, "id": ref_id, "allocated_to": wanted, "note": note}



def _my_invites(db: Session, user: User) -> list[dict]:
    if user.email_unverified_at is not None:
        return []
    mine = {o for (o,) in db.query(OrganizationMembership.organization_id).filter_by(user_id=user.id)}
    rows = (_pending(db).filter(TeamInvite.email == user.email.lower())
            .order_by(TeamInvite.created_at.desc()).all())
    out, seen = [], set()
    for inv in rows:
        if inv.organization_id in mine or inv.organization_id in seen:
            continue
        seen.add(inv.organization_id)
        org = db.get(Organization, inv.organization_id)
        inviter = db.get(User, inv.invited_by_user_id) if inv.invited_by_user_id else None
        out.append({"id": inv.id, "organization": {"id": org.id, "name": org.name} if org else None,
                    "role": inv.role, "invited_by": inviter.email if inviter else None,
                    "expires_at": _iso(inv.expires_at)})
    return out


def workspaces(db: Session, auth: AuthContext) -> dict:
    """The dashboard's picker, and RouterGrowth's own app's (a first-party OAuth token)."""
    user = db.get(User, session_or_own_app_user(auth, "Listing your workspaces"))
    rows = (db.query(OrganizationMembership, Organization)
            .join(Organization, Organization.id == OrganizationMembership.organization_id)
            .filter(OrganizationMembership.user_id == user.id)
            .order_by(OrganizationMembership.created_at).all())
    return {"current": auth.organization.id,
            "items": [{"id": o.id, "name": o.name, "role": m.role, "current": o.id == auth.organization.id}
                      for m, o in rows],
            "invites": _my_invites(db, user)}


def switch(db: Session, auth: AuthContext, organization_id: str) -> dict:
    require_session(auth, "Switching workspace")
    m = membership(db, organization_id, auth.session.user_id)
    org = db.get(Organization, organization_id) if m else None
    if org is None:
        raise err("not_found", "You are not a member of that workspace.")
    token = _new_session(db, auth.session.user_id, org.id)
    auth.session.revoked_at = _now()
    db.commit()
    return _signed_in(token, org, m.role)



def _by_token(db: Session, token: str) -> TeamInvite:
    inv = None
    if token and token.startswith(TOKEN_PREFIX):
        inv = db.query(TeamInvite).filter_by(token_hash=hash_api_key(token)).first()
    if not _open(inv):
        raise err("not_found", "This invite link is no longer valid: it was used, cancelled or has expired. "
                               "Ask for a new one.")
    return inv


def lookup(db: Session, token: str) -> dict:
    """What the invite page shows before anyone signs in. Only the link's
    holder (the invited inbox) can ask."""
    inv = _by_token(db, token)
    org = db.get(Organization, inv.organization_id)
    inviter = db.get(User, inv.invited_by_user_id) if inv.invited_by_user_id else None
    user = db.query(User).filter(func.lower(User.email) == inv.email).first()
    return {"email": inv.email, "role": inv.role,
            "organization": {"id": org.id, "name": org.name},
            "invited_by": inviter.email if inviter else None,
            "expires_at": _iso(inv.expires_at),
            "account": "existing" if user is not None and user.email_unverified_at is None else "new"}


def _prove(db: Session, user: User) -> None:
    """The invite link proves the inbox: an instant signup's unproven account
    is cleaned up the way verify-code does it (verification.prove_inbox)."""
    own = (db.query(OrganizationMembership).filter_by(user_id=user.id, role=OWNER)
           .order_by(OrganizationMembership.created_at).first())
    verification.prove_inbox(db, user, own.organization_id if own else None)


def claim(db: Session, token: str, password: str) -> dict:
    """A new person opens the link, picks a password and lands in the workspace."""
    inv = _by_token(db, token)
    user = db.query(User).filter(func.lower(User.email) == inv.email).with_for_update().first()
    if user is not None and user.email_unverified_at is None:
        raise err("account_exists", f"{inv.email} already has a RouterGrowth account. Sign in as that address, "
                                    "then open the invite link again to join.")
    if user is None:
        user = User(email=inv.email)
        db.add(user)
        db.flush()
    else:
        _prove(db, user)
    user.password_hash = hash_password(password)
    m = _join(db, inv, user)
    org = db.get(Organization, inv.organization_id)
    token_out = _new_session(db, user.id, org.id)
    db.commit()
    return {**_signed_in(token_out, org, m.role), "created": False, "joined": True}


def accept(db: Session, auth: AuthContext, invite_id: str | None = None, token: str | None = None) -> dict:
    """A signed-in person joins: with the emailed link, or from the dashboard's
    list of invites to their proven address."""
    require_session(auth, "Joining a workspace")
    user = db.get(User, auth.session.user_id)
    if token:
        inv = _by_token(db, token)
    else:
        inv = db.get(TeamInvite, invite_id or "")
        if not _open(inv):
            raise err("not_found", "This invite is no longer open: it was used, cancelled or has expired.")
    if inv.email != user.email.lower():
        raise err("forbidden", f"This invite is for {inv.email}, and you are signed in as {user.email}. "
                               f"Sign out, then sign in as {inv.email} to join.")
    if user.email_unverified_at is not None:
        if not token:
            raise err("email_unverified", "Verify your email first (the banner at the top of the dashboard), "
                                          "or open the link in the invite email.")
        _prove(db, user)
    m = _join(db, inv, user)
    org = db.get(Organization, inv.organization_id)
    token_out = _new_session(db, user.id, org.id)
    auth.session.revoked_at = _now()
    db.commit()
    return {**_signed_in(token_out, org, m.role), "joined": True}


def decline(db: Session, auth: AuthContext, invite_id: str) -> dict:
    require_session(auth, "Declining an invite")
    user = db.get(User, auth.session.user_id)
    inv = db.get(TeamInvite, invite_id)
    if not _open(inv) or user is None or inv.email != user.email.lower() or user.email_unverified_at is not None:
        raise err("not_found", "No open invite with that id for you.")
    inv.declined_at = _now()
    db.commit()
    return {"id": inv.id, "declined": True}
