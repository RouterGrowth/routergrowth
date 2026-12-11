"""REST surface for workspace skills (app/skills.py)."""

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import skills
from ..db import get_db
from ..security import AuthContext, get_auth

router = APIRouter(prefix="/v1", tags=["skills"])


class SkillSave(BaseModel):
    content: str = Field(description="The text of SKILL.md, front matter (name, description) included")
    files: dict[str, str] | None = Field(default=None, description="The text files beside SKILL.md, "
                                                                   "path: text, e.g. references/voice.md")
    scope: str | None = Field(default=None, description="personal (only you, the default for a new skill) "
                                                        "or team (everyone in the workspace)")
    name: str | None = Field(default=None, description="Used when SKILL.md has no name: line")


class SkillPatch(BaseModel):
    scope: str = Field(description="personal or team")


@router.get("/skills")
def list_skills(scope: str | None = None, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return skills.listing(db, auth, scope=scope)


@router.get("/skills/{name}")
def get_skill(name: str, file: str | None = None, with_files: bool = False,
              auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return skills.read(db, auth, name, file=file, with_files=with_files)


@router.post("/skills")
def save_skill(body: SkillSave, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return skills.save(db, auth, body.content, files=body.files, scope=body.scope, name=body.name)


@router.patch("/skills/{name}")
def share_skill(name: str, body: SkillPatch, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return skills.set_scope(db, auth, name, body.scope)


@router.delete("/skills/{name}")
def delete_skill(name: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return skills.delete(db, auth, name)
