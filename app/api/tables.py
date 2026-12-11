"""REST surface for workspace tables, suppressions and the repeat-touch window,
plus the workspace feature listing."""

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import clients, features, sendguard, tables, team
from ..db import get_db
from ..security import AuthContext, get_auth

router = APIRouter(prefix="/v1", tags=["tables"])


class TableCreate(BaseModel):
    name: str
    title: str | None = None
    description: str | None = None
    key: str | None = Field(default=None, description="auto (people), domain (companies), email, linkedin, "
                                                      "phone, handle or field:<name>")
    columns: list | None = None


class TablePatch(BaseModel):
    title: str | None = None
    description: str | None = None
    columns: list | None = None
    rename: str | None = None


class TableOwner(BaseModel):
    user_id: str | None = Field(description="A member of the workspace (GET /v1/team), or null for no owner",
                                max_length=64)


class RowsUpsert(BaseModel):
    rows: list = Field(description="1 to 500 objects; status and next_at are row fields, the rest is data")
    mode: str = "merge"
    status: str | None = Field(default=None, description="Status for rows this call creates (default new)")
    title: str | None = None
    description: str | None = None
    key: str | None = None
    columns: list | None = None


class RowsQuery(BaseModel):
    status: str | list[str] | None = None
    where: dict | None = None
    due: bool | None = None
    fields: list[str] | None = None
    order: str | None = None
    limit: int = Field(default=tables.DEFAULT_PAGE, ge=1, le=tables.MAX_PAGE)
    cursor: str | None = None


class RowsUpdate(BaseModel):
    keys: list[str] | None = None
    status: str | list[str] | None = None
    where: dict | None = None
    due: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=tables.MAX_WRITE_ROWS)
    set: dict
    if_status: str | list[str] | None = None


class RowsDelete(BaseModel):
    keys: list[str] | None = None
    status: str | list[str] | None = None
    where: dict | None = None
    due: bool | None = None
    limit: int | None = Field(default=None, ge=1, le=tables.MAX_WRITE_ROWS)


class SuppressBody(BaseModel):
    subjects: list[str]
    reason: str = "manual"
    note: str | None = None
    platform: str | None = None
    client: str | None = Field(default=None, description="one client's list; none: the workspace-wide list")


class UnsuppressBody(BaseModel):
    subjects: list[str]
    platform: str | None = None
    client: str | None = None


class OutboundGuardBody(BaseModel):
    repeat_touch_days: int | None = Field(default=None, description="with client, null hands it back to the "
                                                                    "workspace's window")
    client: str | None = Field(default=None, description="set one client's own window")


class ClientAssignBody(BaseModel):
    client: str | None = Field(default=None, description="the client's name; empty removes the tag")
    domains: list[str] = Field(default_factory=list)
    inboxes: list[str] = Field(default_factory=list)
    accounts: list[str] = Field(default_factory=list, description="connected account names or ids")


class FeaturesBody(BaseModel):
    tables: bool


def _org(auth: AuthContext, db: Session) -> str:
    """The workspace (tables are on for every workspace)."""
    features.require(db, auth.organization.id, "tables")
    return auth.organization.id


def _who(auth: AuthContext) -> str:
    if auth.api_key is not None:
        return f"api_key:{auth.api_key.id}"
    if auth.oauth_token is not None:
        return f"oauth:{auth.oauth_token.client_id}"
    return f"session:{auth.session.user_id}" if auth.session is not None else "unknown"


@router.get("/features")
def get_features(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The workspace features and whether each is on. Tables are on for every workspace."""
    return features.listing(db, auth.organization.id)


@router.post("/features")
def set_features(body: FeaturesBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Tables are on for every workspace: true answers the listing, false is refused. To stop blocking
    repeat first messages, set repeat_touch_days to 0 with /v1/outbound-guard (docs: /docs/api/tables)."""
    if auth.oauth_token is not None and auth.oauth_token.scope != "mcp":
        from ..errors import err
        raise err("forbidden", "This grant cannot change workspace features.")
    return features.set_feature(db, auth.organization.id, "tables", body.tables, by=_who(auth))


@router.get("/tables")
def list_tables(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Every table in the workspace with row counts by status, and the quota."""
    return tables.list_tables(db, _org(auth, db))


@router.post("/tables", status_code=201)
def create_table(body: TableCreate, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Create a table up front (optional: the first row write creates one)."""
    t = tables.create_table(db, _org(auth, db), body.name, title=body.title, description=body.description,
                            key=body.key, columns=body.columns)
    return tables.table_summary(t)


@router.get("/tables/{name}")
def describe_table(name: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The table: counts by status, rows due, columns with fill rates, the latest rows."""
    return tables.describe(db, _org(auth, db), name)


@router.patch("/tables/{name}")
def patch_table(name: str, body: TablePatch, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    fields = body.model_dump(exclude_unset=True)
    t = tables.update_table(db, _org(auth, db), name, rename=fields.pop("rename", None),
                            **{k: v for k, v in fields.items() if k in ("title", "description", "columns")})
    return tables.table_summary(t)


@router.put("/tables/{name}/owner")
def set_table_owner(name: str, body: TableOwner, auth: AuthContext = Depends(get_auth),
                    db: Session = Depends(get_db)):
    """Hand the table to a teammate, or to nobody with user_id null. Its creator owns it at
    first. For the workspace's admins and the current owner; who may open it does not change."""
    t = tables.set_owner(db, _org(auth, db), name, body.user_id, by=team.caller_user_id(auth),
                         admin=team.is_admin(db, auth))
    return tables.table_summary(t)


@router.delete("/tables/{name}")
def drop_table(name: str, confirm: bool = False, auth: AuthContext = Depends(get_auth),
               db: Session = Depends(get_db)):
    """Delete the table and its rows for good (?confirm=true). Suppressions stay."""
    return tables.drop_table(db, _org(auth, db), name, confirm=confirm)


@router.get("/tables/{name}/rows")
def get_rows(name: str, status: str | None = None, due: bool | None = None, fields: str | None = None,
             order: str | None = None, limit: int = tables.DEFAULT_PAGE, cursor: str | None = None,
             auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Rows, filtered by status (comma-separated) and due. POST .../rows/query filters on data fields."""
    return tables.query_rows(db, _org(auth, db), name, status=status.split(",") if status else None, due=due,
                             fields=fields.split(",") if fields else None, order=order, limit=limit, cursor=cursor)


@router.post("/tables/{name}/rows/query")
def query_rows(name: str, body: RowsQuery, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Rows matching status, due and data-field filters (where), projected with fields, paginated."""
    return tables.query_rows(db, _org(auth, db), name, status=body.status, where=body.where, due=body.due,
                             fields=body.fields, order=body.order, limit=body.limit, cursor=body.cursor)


@router.post("/tables/{name}/rows")
def upsert_rows(name: str, body: RowsUpsert, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Insert or merge rows by identity; the first write to a new name creates the table."""
    return tables.upsert(db, _org(auth, db), name, body.rows, mode=body.mode, default_status=body.status,
                         create={"title": body.title, "description": body.description, "key": body.key,
                                 "columns": body.columns})


@router.patch("/tables/{name}/rows")
def update_rows(name: str, body: RowsUpdate, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Patch rows by keys, or by filter with a limit. if_status makes the status change a claim."""
    return tables.update_rows(db, _org(auth, db), name, keys=body.keys, status=body.status, where=body.where,
                              due=body.due, set_=body.set, if_status=body.if_status, limit=body.limit)


@router.post("/tables/{name}/rows/delete")
def delete_rows(name: str, body: RowsDelete, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return tables.delete_rows(db, _org(auth, db), name, keys=body.keys, status=body.status, where=body.where,
                              due=body.due, limit=body.limit)


@router.delete("/tables/{name}/rows/{key:path}")
def delete_row(name: str, key: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return tables.delete_rows(db, _org(auth, db), name, keys=[key])


@router.get("/tables/{name}/export.csv")
def export_csv(name: str, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    body = tables.export_csv(db, _org(auth, db), name)
    return Response(content=body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{tables.slug(name)}.csv"'})


@router.post("/tables/{name}/import")
async def import_csv(name: str, request: Request, status: str | None = None,
                     auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Upsert every row of a CSV (the request body, first line the column names)."""
    raw = await request.body()
    return tables.import_csv(db, _org(auth, db), name, raw.decode("utf-8", errors="replace"), default_status=status)


@router.get("/suppressions")
def list_suppressions(kind: str | None = None, reason: str | None = None, client: str | None = None,
                      limit: int = tables.DEFAULT_PAGE, cursor: str | None = None,
                      auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """client: one client's list; "none": the workspace-wide list alone; left out: every list."""
    return tables.list_suppressions(db, _org(auth, db), kind=kind, reason=reason, limit=limit, cursor=cursor,
                                    client=client)


@router.post("/suppressions")
def add_suppressions(body: SuppressBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Never contact these again, on any channel: emails, domains, LinkedIn URLs, phones, platform:handle.
    With client, only that client's sends are held to it."""
    return tables.suppress(db, _org(auth, db), body.subjects, reason=body.reason, note=body.note,
                           platform=body.platform, client=body.client)


@router.post("/suppressions/remove")
def remove_suppressions(body: UnsuppressBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    return tables.unsuppress(db, _org(auth, db), body.subjects, platform=body.platform, client=body.client)


@router.get("/outbound-guard")
def get_outbound_guard(client: str | None = None, auth: AuthContext = Depends(get_auth),
                       db: Session = Depends(get_db)):
    return _guard(db, _org(auth, db), client)


@router.post("/outbound-guard")
def set_outbound_guard(body: OutboundGuardBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The repeat first-touch window in days; 0 turns it off. With client, that client's own window."""
    org = _org(auth, db)
    if body.client and body.client.strip():
        clients.set_repeat_days(db, org, body.client, body.repeat_touch_days)
        return _guard(db, org, body.client)
    if body.repeat_touch_days is None:
        from ..errors import err
        raise err("invalid_request", "repeat_touch_days is a whole number of days (0 turns the guard off).")
    return sendguard.set_repeat_days(db, org, body.repeat_touch_days)


def _guard(db: Session, org: str, client: str | None) -> dict:
    out = sendguard.status(db, org)
    name = clients.norm(client)
    if not name:
        return out
    own = clients.repeat_days(db, org, name)
    days = out["repeat_touch_days"] if own is None else own
    return {"client": name, "repeat_touch_days": days, "enabled": days > 0,
            "window": "workspace" if own is None else "own",
            "note": (f"Client {name} follows the workspace's window." if own is None else
                     f"Client {name} has its own window: {days} days." if days else
                     f"Off for client {name}: its repeat first touches are not checked. Suppressions always are.")}


@router.get("/clients")
def list_clients(auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """The workspace's clients: what is tagged with each, its repeat window, its suppressions, its runs and spend."""
    org = _org(auth, db)
    return clients.listing(db, org, sendguard.repeat_days(db, org), auth.environment)


@router.post("/clients/assign")
def assign_client(body: ClientAssignBody, auth: AuthContext = Depends(get_auth), db: Session = Depends(get_db)):
    """Tag domains, mailboxes and connected accounts with a client. A mailbox takes its domain's client unless
    it has one of its own. An empty client removes the tag."""
    return clients.assign(db, _org(auth, db), body.client, domains=body.domains, inboxes=body.inboxes,
                          accounts=body.accounts)
