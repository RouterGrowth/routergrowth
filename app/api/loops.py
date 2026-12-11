"""Loops over REST: /v1/loops. The same functions the MCP `loop` and `loops`
tools call (app/loops.py), so the two surfaces cannot drift."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import loops, sequences
from ..db import get_db
from ..security import AuthContext, get_auth

router = APIRouter(prefix="/v1/loops", tags=["loops"])


class Schedule(BaseModel):
    every: str | None = None
    at: str | None = None
    timezone: str | None = None
    on: str | None = None


class LoopCreate(BaseModel):
    name: str
    kind: str | None = None
    prompt: str | None = None
    sequence: dict | None = None
    schedule: Schedule = Field(default_factory=Schedule)
    max_cost_per_run: str | None = None
    table: str | None = None
    notify: str | None = None
    send_mode: str | None = None
    max_sends_per_run: int | None = None
    model: str | None = None
    effort: str | None = None
    run_now: bool = False


class LoopUpdate(BaseModel):
    name: str | None = None
    prompt: str | None = None
    sequence: dict | None = None
    schedule: Schedule | None = None
    max_cost_per_run: str | None = None
    table: str | None = None
    notify: str | None = None
    send_mode: str | None = None
    max_sends_per_run: int | None = None
    model: str | None = None
    effort: str | None = None
    status: str | None = None


class PreviewBody(BaseModel):
    sequence: dict
    step: int = 0
    rows: int = 3
    row_ids: list[str] | None = None


class ContactsBody(BaseModel):
    contacts: list[str] | None = None


class MessageBody(BaseModel):
    text: str | None = None
    subject: str | None = None


class DraftsBody(BaseModel):
    drafts: list[int] | None = None
    action: str = "send"


def _args(body: BaseModel) -> dict:
    out = body.model_dump(exclude_none=True)
    if isinstance(out.get("schedule"), dict):
        out["schedule"] = {k: v for k, v in out["schedule"].items() if v is not None}
    return out


@router.post("", status_code=201)
def create_loop(body: LoopCreate, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Save a job that runs by itself on a schedule, capped per run."""
    return loops.create(db, auth, _args(body))


@router.get("")
def list_loops(limit: int = 50, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    loops.require(auth)
    return loops.listing(db, auth.organization.id, limit=limit)


@router.post("/preview")
def preview_sequence(body: PreviewBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Write one step of a sequence for a few people of its list, without sending. AI writing is billed."""
    return sequences.preview(db, auth, body.sequence, step=body.step, rows=body.rows, row_ids=body.row_ids)


@router.get("/runs/{loop_run_id}")
def get_loop_run(loop_run_id: str, wait: int = 0, auth: AuthContext = Depends(get_auth),
                 db: Session = Depends(get_db)):
    """One run in full: the report, the cost and the drafts. `wait` holds while it is still going."""
    loops.require(auth)
    return loops.read_run(db, auth.organization.id, loop_run_id, wait=wait)


@router.post("/runs/{loop_run_id}/drafts")
def act_on_drafts(loop_run_id: str, body: DraftsBody, auth: AuthContext = Depends(get_auth),
                  db: Session = Depends(get_db)):
    """Send (or dismiss) the drafts a run left: every message of a loop in review mode, and what
    an auto loop wanted to send past its limit."""
    if body.action == "dismiss":
        return loops.dismiss_drafts(db, auth, loop_run_id, body.drafts)
    return loops.send_drafts(db, auth, loop_run_id, body.drafts)


@router.get("/{loop_id}")
def get_loop(loop_id: str, limit: int = 10, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    loops.require(auth)
    return loops.read(db, auth.organization.id, loop_id, limit=limit)


@router.patch("/{loop_id}")
def update_loop(loop_id: str, body: LoopUpdate, auth: AuthContext = Depends(get_auth),
                db: Session = Depends(get_db)):
    args = _args(body)
    status = args.pop("status", None)
    out = loops.update(db, auth, loop_id, args) if args else None
    if status == "paused":
        out = loops.pause(db, auth, loop_id)
    elif status == "active":
        out = loops.resume(db, auth, loop_id)
    return out or loops.read(db, auth.organization.id, loop_id)


@router.delete("/{loop_id}")
def delete_loop(loop_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return loops.delete(db, auth, loop_id)


@router.post("/{loop_id}/run", status_code=202)
def run_loop_now(loop_id: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Start a run outside the schedule; read it at GET /v1/loops/runs/{loop_run_id}."""
    return loops.run_now(db, auth, loop_id)


@router.get("/{loop_id}/contacts")
def sequence_contacts(loop_id: str, status: str | None = None, limit: int = 50, offset: int = 0,
                      auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """A sequence loop's people: where each one is, the message waiting, what was sent."""
    return sequences.contacts(db, auth, loop_id, status=status, limit=limit, offset=offset)


@router.post("/{loop_id}/approve")
def approve_messages(loop_id: str, body: ContactsBody, auth: AuthContext = Depends(get_auth),
                     db: Session = Depends(get_db)):
    """Queue a sequence's drafted messages; they go out a few minutes apart."""
    return sequences.approve(db, auth, loop_id, body.contacts)


@router.post("/{loop_id}/skip")
def skip_people(loop_id: str, body: ContactsBody, auth: AuthContext = Depends(get_auth),
                db: Session = Depends(get_db)):
    """Take people out of a sequence: nothing more goes to them."""
    return sequences.skip(db, auth, loop_id, body.contacts)


@router.patch("/{loop_id}/contacts/{contact_id}")
def edit_message(loop_id: str, contact_id: str, body: MessageBody, auth: AuthContext = Depends(get_auth),
                 db: Session = Depends(get_db)):
    """Change the words of one drafted or queued message."""
    return sequences.edit(db, auth, loop_id, contact_id, body.text, body.subject)
