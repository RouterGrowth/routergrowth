"""The public privacy opt-out, called by /privacy/opt-out on the frozen site.
Unauthenticated by design: the emailed token is the only credential, and the
quotas live in app/optouts.py."""

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import optouts
from ..db import get_db

router = APIRouter(prefix="/v1/privacy/opt-out", tags=["privacy"], include_in_schema=False)


class SubmitBody(BaseModel):
    email: str = Field(max_length=254)
    identifiers: list[str] = Field(default_factory=list, max_length=20)
    company_url: str = Field(default="", max_length=300)
    elapsed_ms: int | None = None


class TokenBody(BaseModel):
    token: str = Field(max_length=128)


@router.post("")
def submit(body: SubmitBody, request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return optouts.submit(db, request, body.email, body.identifiers, body.company_url, body.elapsed_ms)


@router.post("/preview")
def preview(body: TokenBody, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return optouts.preview(db, body.token)


@router.post("/confirm")
def confirm(body: TokenBody, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return optouts.confirm(db, body.token)
