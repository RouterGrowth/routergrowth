"""Team access over REST: /v1/team (the workspace's people and invites) and
/v1/workspaces (the signed-in person's workspaces). The rules live in
app/team.py."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import team
from ..db import get_db
from ..security import AuthContext, get_auth

router = APIRouter(prefix="/v1", tags=["team"])


class InviteBody(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: str = team.MEMBER


class RoleBody(BaseModel):
    role: str


class AccessBody(BaseModel):
    user_ids: list[str] = Field(default_factory=list, max_length=200)


class SwitchBody(BaseModel):
    organization_id: str


class AcceptBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class ClaimBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(min_length=8, max_length=200)


@router.get("/team")
def get_team(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The workspace's people with their roles, open invites, and what the caller may do."""
    return team.team(db, auth)


@router.post("/team/invites", status_code=201)
def create_invite(body: InviteBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Invite someone by email (admins, dashboard session only). People are free: the
    team shares the wallet. A second invite to the same address replaces the first."""
    return team.invite(db, auth, body.email, body.role)


@router.delete("/team/invites/{invite_id}")
def cancel_invite(invite_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return team.revoke_invite(db, auth, invite_id)


@router.patch("/team/members/{user_id}")
def change_role(user_id: str, body: RoleBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Make someone an admin or a member (admins only). The owner stays owner."""
    return team.set_role(db, auth, user_id, body.role)


@router.delete("/team/members/{user_id}")
def remove_member(user_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Remove someone (admins), or leave (your own user id). Their sessions and
    connected apps on this workspace, and the API keys they created here, stop working."""
    return team.remove(db, auth, user_id)


@router.get("/team/access")
def get_access(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Every list, mailbox and connected account with the people it is allocated to (admins).
    A member uses a mailbox or an account only when it is allocated to them or they connected
    it; a list is open to the whole team until it is allocated to chosen people."""
    return team.access_overview(db, auth)


@router.put("/team/access/{kind}/{ref_id}")
def put_access(kind: str, ref_id: str, body: AccessBody, auth: AuthContext = Depends(get_auth),
               db: Session = Depends(get_db)):
    """Allocate one `account` (a mailbox or a connected account) or `list` to exactly
    these people; an empty user_ids clears it. Admins, dashboard session only."""
    return team.set_access(db, auth, kind, ref_id, body.user_ids)


@router.get("/team/invites/lookup")
def lookup_invite(token: str, db: Session = Depends(get_db)):
    """What an invite link offers, before sign-in. Only the link's holder can ask."""
    return team.lookup(db, token)


@router.post("/team/invites/claim")
def claim_invite(body: ClaimBody, db: Session = Depends(get_db)):
    """A new person joins from the emailed link and picks a password. Returns a
    dashboard session for the workspace."""
    return team.claim(db, body.token, body.password)


@router.post("/team/invites/accept")
def accept_invite_link(body: AcceptBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Join with the emailed link's token, as the signed-in person it names.
    Returns a session for the new workspace."""
    return team.accept(db, auth, token=body.token)


@router.post("/team/invites/{invite_id}/accept")
def accept_invite(invite_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Join a workspace that invited your proven address (listed under /v1/workspaces).
    Returns a session for it."""
    return team.accept(db, auth, invite_id=invite_id)


@router.post("/team/invites/{invite_id}/decline")
def decline_invite(invite_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return team.decline(db, auth, invite_id)


@router.get("/workspaces")
def list_workspaces(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Every workspace the signed-in person belongs to, and invites waiting for them."""
    return team.workspaces(db, auth)


@router.post("/workspaces/switch")
def switch_workspace(body: SwitchBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Open another of your workspaces: returns a session for it and signs out this one."""
    return team.switch(db, auth, body.organization_id)
