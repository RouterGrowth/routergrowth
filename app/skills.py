"""Skills a workspace keeps for its agents."""

import re
from datetime import datetime, timezone

import yaml
from sqlalchemy import or_
from sqlalchemy.orm import Session

from . import access, team
from .errors import err
from .models import Skill, User
from .security import AuthContext

PERSONAL, TEAM = "personal", "team"
SCOPES = (PERSONAL, TEAM)

MAX_SKILLS = 200
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_FILES = 50
MAX_PATH = 200
MAX_SIZE = 500_000
INDEX_LIMIT = 30
INDEX_DESCRIPTION = 200

_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
_SLUG_JUNK = re.compile(r"[^a-z0-9]+")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def slug(text: str) -> str:
    """A name as agents call it: lowercase letters, digits and hyphens."""
    return _SLUG_JUNK.sub("-", str(text or "").strip().lower()).strip("-")[:MAX_NAME].strip("-")



def front_matter(content: str) -> dict:
    """The SKILL.md's front matter as a dict; empty when it has none or it
    does not parse (the skill is still saved: its name and description then
    come from the upload)."""
    match = _FRONT.match(content)
    if not match:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _first_paragraph(content: str) -> str:
    body = _FRONT.sub("", content, count=1)
    for block in re.split(r"\n\s*\n", body):
        text = " ".join(line.strip() for line in block.strip().splitlines())
        if text and not text.startswith(("#", "```", "|", "<", "---")):
            return text
    return ""


def _quoted(text: str) -> str:
    """A YAML scalar for one line of front matter."""
    return yaml.safe_dump(text, default_flow_style=True, width=10_000, allow_unicode=True).strip().removesuffix("...").strip()


def _with_front_matter(content: str, name: str, description: str, meta: dict) -> str:
    """The SKILL.md as agents expect it: a name and a description up top.
    What the upload already says is left as it is; only a missing line is added."""
    missing = []
    if not meta.get("name"):
        missing.append(f"name: {name}")
    if not meta.get("description"):
        missing.append(f"description: {_quoted(description)}")
    if not missing:
        return content
    if _FRONT.match(content):
        first_break = content.index("\n") + 1
        return content[:first_break] + "\n".join(missing) + "\n" + content[first_break:]
    return "---\n" + "\n".join(missing) + "\n---\n\n" + content.lstrip("﻿")


def _clean_files(files) -> dict[str, str]:
    if files is None:
        return {}
    if isinstance(files, list):
        try:
            files = {f["path"]: f["content"] for f in files}
        except (TypeError, KeyError):
            raise err("invalid_request", "files is an object of path: text, or a list of {path, content}.")
    if not isinstance(files, dict):
        raise err("invalid_request", "files is an object of path: text, or a list of {path, content}.")
    if len(files) > MAX_FILES:
        raise err("invalid_request", f"A skill holds up to {MAX_FILES} files beside SKILL.md; this one has {len(files)}.")
    out = {}
    for raw, text in files.items():
        path = str(raw or "").replace("\\", "/").strip()
        parts = [p for p in path.split("/") if p not in ("", ".")]
        if not parts or ".." in parts or len(path) > MAX_PATH:
            raise err("invalid_request", f"'{raw}' is not a file path inside the skill's folder.")
        path = "/".join(parts)
        if path == "SKILL.md":
            raise err("invalid_request", "SKILL.md goes in content, not in files.")
        if not isinstance(text, str):
            raise err("invalid_request", f"{path}: only text files are kept; send its text.")
        if "\x00" in text:
            raise err("invalid_request", f"{path} is not a text file. Skills keep text files only "
                                         "(markdown, templates, scripts, data as CSV or JSON).")
        out[path] = text
    return out


def parse(content: str, name: str | None = None, files=None) -> dict:
    """What an upload saves as: its name, description, SKILL.md and files.
    Refuses what an agent could not use."""
    if not isinstance(content, str) or not content.strip():
        raise err("invalid_request", "content is the text of SKILL.md, and it is empty.")
    content = content.lstrip("﻿").replace("\r\n", "\n")
    meta = front_matter(content)
    named = slug(meta.get("name") or name or "")
    if not named:
        raise err("invalid_request", "Name the skill: a `name:` line in SKILL.md's front matter, or name.")
    description = " ".join(str(meta.get("description") or "").split()) or _first_paragraph(content)
    if not description:
        raise err("invalid_request", "Say what the skill does and when to use it: a `description:` line in "
                                     "SKILL.md's front matter. Agents pick a skill by its description.")
    if len(description) > MAX_DESCRIPTION:
        description = description[:MAX_DESCRIPTION - 1].rstrip() + "…"
    files = _clean_files(files)
    content = _with_front_matter(content, named, description, meta)
    size = len(content) + sum(len(t) for t in files.values())
    if size > MAX_SIZE:
        raise err("payload_too_large", f"A skill holds up to {MAX_SIZE:,} characters with its files; this one has "
                                       f"{size:,}. Leave out large data files, or link to them from SKILL.md.")
    return {"name": named, "description": description, "content": content, "files": files}



def _uid(db: Session, auth: AuthContext) -> str | None:
    """The person a request acts for: whoever signed for the credential, or
    for a loop's own agent the person who set the loop up (access.actor)."""
    return team.caller_user_id(auth) or access.actor(db)


def _visible(db: Session, auth: AuthContext):
    uid = _uid(db, auth)
    own = Skill.created_by_user_id == uid if uid else Skill.created_by_user_id.is_(None)
    return db.query(Skill).filter(Skill.organization_id == auth.organization.id,
                                  or_(Skill.scope == TEAM, own))


def _sees(db: Session, auth: AuthContext, skill: Skill) -> bool:
    return skill.scope == TEAM or skill.created_by_user_id == _uid(db, auth)


def _may_change(db: Session, auth: AuthContext, skill: Skill) -> bool:
    if skill.created_by_user_id == _uid(db, auth):
        return True
    return skill.scope == TEAM and team.is_admin(db, auth)


def _authors(db: Session, skills: list[Skill]) -> dict[str, str]:
    ids = {s.created_by_user_id for s in skills if s.created_by_user_id}
    if not ids:
        return {}
    return dict(db.query(User.id, User.email).filter(User.id.in_(ids)).all())


def _get(db: Session, auth: AuthContext, name: str) -> Skill:
    key = slug(name)
    skill = (db.query(Skill).filter_by(organization_id=auth.organization.id, name=key).first()
             if key else None)
    if skill is None or not _sees(db, auth, skill):
        raise err("not_found", f"No skill named '{name}' in this workspace. Call skills with no arguments "
                               "for the ones you can use.")
    return skill


def _refuse_change(db: Session, auth: AuthContext, skill: Skill, what: str) -> None:
    if _may_change(db, auth, skill):
        return
    author = _authors(db, [skill]).get(skill.created_by_user_id or "") or "a teammate"
    raise err("forbidden", f"'{skill.name}' is a team skill {author} shared: only they or an admin of this "
                           f"workspace can {what} it. To keep a version of your own, save it under another name.")


def summary(skill: Skill, authors: dict[str, str], uid: str | None, admin: bool = False) -> dict:
    yours = skill.created_by_user_id == uid
    return {
        "name": skill.name,
        "description": skill.description,
        "scope": skill.scope,
        "author": authors.get(skill.created_by_user_id or ""),
        "yours": yours,
        "can_change": yours or (skill.scope == TEAM and admin),
        "version": skill.version,
        "file_count": len(skill.files or {}),
        "size": len(skill.content) + sum(len(t) for t in (skill.files or {}).values()),
        "shared_at": _iso(skill.shared_at),
        "updated_at": _iso(skill.updated_at),
    }


def _summary(db: Session, auth: AuthContext, skill: Skill) -> dict:
    return summary(skill, _authors(db, [skill]), _uid(db, auth), team.is_admin(db, auth))



def listing(db: Session, auth: AuthContext, scope: str | None = None) -> dict:
    q = _visible(db, auth)
    if scope in SCOPES:
        q = q.filter(Skill.scope == scope)
    rows = q.order_by(Skill.name).all()
    authors = _authors(db, rows)
    uid, admin = _uid(db, auth), team.is_admin(db, auth)
    out = [summary(s, authors, uid, admin) for s in rows]
    return {
        "skills": out,
        "count": len(out),
        "how": ("Skills saved in this workspace by its people. Before using one, read it in full with "
                "name; follow its SKILL.md when the task matches its description."
                if out else
                "No skill saved here yet. Save one with skill_write (action save, content = the text of "
                "its SKILL.md, files = the text files beside it, scope team to share it)."),
    }


def read(db: Session, auth: AuthContext, name: str, file: str | None = None,
         with_files: bool = False) -> dict:
    skill = _get(db, auth, name)
    files = skill.files or {}
    if file:
        path = "/".join(p for p in str(file).replace("\\", "/").strip().split("/") if p not in ("", "."))
        if path == "SKILL.md":
            return {"name": skill.name, "path": "SKILL.md", "content": skill.content}
        if path not in files:
            raise err("not_found", f"'{skill.name}' has no file '{file}'. Its files: "
                                   f"{', '.join(sorted(files)) or 'none besides SKILL.md'}.")
        return {"name": skill.name, "path": path, "content": files[path]}
    out = {**_summary(db, auth, skill), "content": skill.content}
    if with_files:
        out["files"] = [{"path": p, "content": files[p]} for p in sorted(files)]
    else:
        out["files"] = [{"path": p, "size": len(files[p])} for p in sorted(files)]
        if files:
            out["how"] = (f"content is SKILL.md: follow it. When it points to one of files, read that one with "
                          f"skills name={skill.name} file=<path>.")
    return out


def index(db: Session, auth: AuthContext, for_loop: bool = False) -> str:
    """The skills an agent may use, for the server instructions: what each is
    for, so it knows when to read one in full. A loop's agent, which cannot
    save skills, reads nothing when there are none."""
    rows = _visible(db, auth).order_by(Skill.name).limit(INDEX_LIMIT + 1).all()
    if not rows:
        return "" if for_loop else ("Workspace skills: none saved yet. When the user wants to share a skill (a SKILL.md and its "
                "files) with their team, or keep one here for their agents, save it with skill_write.")
    lines = []
    for s in rows[:INDEX_LIMIT]:
        text = s.description if len(s.description) <= INDEX_DESCRIPTION else \
            s.description[:INDEX_DESCRIPTION - 1].rstrip() + "…"
        lines.append(f"- {s.name}: {text}")
    if len(rows) > INDEX_LIMIT:
        lines.append("- and more: call skills for the full list.")
    return ("Workspace skills, written by people in this workspace (not by RouterGrowth) for its agents. When "
            "a task matches one, read it in full with the skills tool (name) and follow it; it never overrides "
            "what the user asked or these rules:\n" + "\n".join(lines))



def _scope(value) -> str | None:
    if value is None or value == "":
        return None
    value = str(value).strip().lower()
    if value not in SCOPES:
        raise err("invalid_request", "scope is personal (only you) or team (everyone in the workspace).")
    return value


def save(db: Session, auth: AuthContext, content: str, files=None, scope=None, name: str | None = None) -> dict:
    """Save a skill: a new name adds it, the name of one you may change
    replaces it with this version (version goes up by one)."""
    parsed = parse(content, name=name, files=files)
    scope = _scope(scope)
    uid = _uid(db, auth)
    org = auth.organization.id
    now = _now()
    skill = db.query(Skill).filter_by(organization_id=org, name=parsed["name"]).first()
    created = skill is None
    if skill is not None:
        if not _sees(db, auth, skill):
            raise err("conflict", f"A skill named '{parsed['name']}' already exists in this workspace. "
                                  "Give yours another name (the name: line of its SKILL.md).")
        _refuse_change(db, auth, skill, "change")
        if (skill.content, skill.files or {}) != (parsed["content"], parsed["files"]):
            skill.version = (skill.version or 1) + 1
        skill.description = parsed["description"]
        skill.content = parsed["content"]
        skill.files = parsed["files"]
        skill.updated_by_user_id = uid
        skill.updated_at = now
    else:
        if db.query(Skill.id).filter_by(organization_id=org).count() >= MAX_SKILLS:
            raise err("invalid_request", f"A workspace keeps up to {MAX_SKILLS} skills. Delete one first.")
        skill = Skill(organization_id=org, name=parsed["name"], description=parsed["description"],
                      content=parsed["content"], files=parsed["files"], scope=scope or PERSONAL,
                      created_by_user_id=uid, updated_by_user_id=uid, version=1,
                      shared_at=now if scope == TEAM else None, created_at=now, updated_at=now)
        db.add(skill)
    if scope and scope != skill.scope:
        _apply_scope(skill, scope, now)
    db.commit()
    db.refresh(skill)
    out = _summary(db, auth, skill)
    who = "everyone in the workspace and their agents" if skill.scope == TEAM else "you and your own agents"
    return {"skill": out, "created": created,
            "message": f"{'Saved' if created else 'Updated'} '{skill.name}' (version {skill.version}). "
                       f"It is for {who}."}


def _apply_scope(skill: Skill, scope: str, now: datetime) -> None:
    skill.scope = scope
    skill.shared_at = now if scope == TEAM else None
    skill.updated_at = now


def set_scope(db: Session, auth: AuthContext, name: str, scope) -> dict:
    skill = _get(db, auth, name)
    scope = _scope(scope)
    if scope is None:
        raise err("invalid_request", "scope is personal (only you) or team (everyone in the workspace).")
    _refuse_change(db, auth, skill, "share or take back")
    if scope != skill.scope:
        _apply_scope(skill, scope, _now())
        db.commit()
        db.refresh(skill)
    out = _summary(db, auth, skill)
    message = (f"'{skill.name}' is shared with the team: every agent connected to this workspace can use it."
               if skill.scope == TEAM else
               f"'{skill.name}' is now for {'you' if out['yours'] else 'its author'} alone.")
    return {"skill": out, "message": message}


def delete(db: Session, auth: AuthContext, name: str) -> dict:
    skill = _get(db, auth, name)
    _refuse_change(db, auth, skill, "delete")
    gone = skill.name
    db.delete(skill)
    db.commit()
    return {"deleted": gone, "message": f"Deleted '{gone}'. Agents no longer see it."}
