"""The page where a person pastes their own API key for a tool they pay themselves
(2026-12-08): the only door a customer-supplied key comes in by."""
from __future__ import annotations

import html
import logging
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from . import adapters, keyvault
from .adapters import keyed
from .adapters.base import Secret
from .adapters.connected import now, return_origins
from .catalog import PROVIDERS
from .db import get_db
from .models import Organization

log = logging.getLogger(__name__)
router = APIRouter(include_in_schema=False)

_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
_LOCK = ('<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><rect x="2.5" y="6" width="9" height="6.5" rx="1.5" '
         'fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M4.5 6V4.3a2.5 2.5 0 0 1 5 0V6" fill="none" '
         'stroke="currentColor" stroke-width="1.3"/></svg>')


def keyed_adapter(provider: str):
    """The adapter class of a provider connected by key, or None."""
    entry = adapters.LIVE_ADAPTERS.get(provider)
    if not entry:
        return None
    cls = getattr(adapters._module(provider), entry[1], None)
    return cls if isinstance(cls, type) and issubclass(cls, keyed.KeyedApp) else None


def _page(title: str, inner: str, status: int = 200) -> HTMLResponse:
    from .oauth import _page as shell
    page = shell(title, inner, status=status)
    page.headers.update(_HEADERS)
    return page


def _dead(detail: str, status: int = 410) -> HTMLResponse:
    return _page("This link no longer works",
                 f"<h1>This link no longer works</h1><p class='lead'>{html.escape(detail)}</p>"
                 "<p class='muted-note'>Ask your agent for a fresh one, or connect from the Apps page of your "
                 "RouterGrowth workspace.</p>", status=status)


def _done(app: str, workspace: str, name: str, does: str = "read") -> HTMLResponse:
    return _page(f"{app} connected",
                 f"<h1>{html.escape(app)} is connected</h1>"
                 f"<p class='lead'>The workspace <b>{html.escape(workspace)}</b> can now {html.escape(does)} your {html.escape(app)} "
                 f"account through the connection <b>{html.escape(name)}</b>. You can close this tab and go back to "
                 "your agent.</p>"
                 f"<p class='muted-note'>To end it, ask your agent to disconnect {html.escape(app)}, or rotate the key "
                 f"in {html.escape(app)}.</p>")


def _form(cls, workspace: str, name: str, error: str = "", status: int = 200) -> HTMLResponse:
    app = html.escape(cls.APP)
    return _page(f"Connect {cls.APP}", f"""
<h1>Connect {app}</h1>
<p class="lead">Paste your {app} API key to let your agent {html.escape(cls.KEY_DOES)} your {app} account from RouterGrowth.</p>
<div class="ws"><i class="mark" aria-hidden="true"></i><span>RouterGrowth workspace</span><b>{html.escape(workspace)}</b></div>
<p class="small">Only continue if you asked for this connection in that workspace. Connection name: <b>{html.escape(name)}</b>.</p>
<form method="post" autocomplete="off">
  <label for="api_key">{app} API key</label>
  <input id="api_key" name="api_key" type="password" required maxlength="{keyvault.MAX_KEY}" autocomplete="off"
         autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true"/>
  <p class="small">Where to find it: {html.escape(cls.KEY_WHERE)}.</p>
  <p class="err" role="alert">{html.escape(error)}</p>
  <button class="primary" type="submit">Connect {app}</button>
</form>
<div class="safe">{_LOCK}<span>{html.escape(cls.KEY_NOTE)}</span></div>""", status=status)


def _pasted(body: bytes) -> Secret | None:
    """The key from the posted form, or None when what was pasted cannot be one. The plain
    value lives only in this frame, under a name error reporters scrub."""
    api_key = (parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).get("api_key") or [""])[0].strip()
    if not api_key or len(api_key) > keyvault.MAX_KEY or any(c.isspace() for c in api_key):
        return None
    return Secret(api_key)


def _load(token: str, db: Session):
    """(info, adapter class, store, row, workspace name), or the page that says why not."""
    from .executor import ResourceStore
    info = keyed.read_token(token)
    if info is None:
        return _dead("It was changed or it has expired: these links last a few minutes.")
    cls = keyed_adapter(info["provider"])
    if cls is None or info["provider"] not in PROVIDERS or not keyvault.configured():
        return _dead("This connection is not available right now.", status=404)
    org = db.get(Organization, info["organization_id"])
    if org is None:
        return _dead("The workspace it was made for no longer exists.", status=404)
    store = ResourceStore(db, org.id, info["provider"])
    row = store.get(cls.KIND, info["name"])
    if row is None or str(row["external_id"]) != info["connection_id"]:
        return _dead("A newer link was made for this connection, or the connection was removed.")
    return info, cls, store, row, (org.name or "your workspace")


@router.get("/connect/key/{token}")
def paste_page(token: str, db: Session = Depends(get_db)):
    loaded = _load(token, db)
    if isinstance(loaded, HTMLResponse):
        return loaded
    info, cls, _store, row, workspace = loaded
    if (row["meta"] or {}).get("status") == "OK":
        return _done(cls.APP, workspace, info["name"], cls.KEY_DOES)
    return _form(cls, workspace, info["name"])


@router.post("/connect/key/{token}")
async def paste_key(token: str, request: Request, db: Session = Depends(get_db)):
    loaded = _load(token, db)
    if isinstance(loaded, HTMLResponse):
        return loaded
    info, cls, store, row, workspace = loaded
    meta = dict(row["meta"] or {})
    if meta.get("status") == "OK":
        return _done(cls.APP, workspace, info["name"], cls.KEY_DOES)
    attempts = int(meta.get("attempts") or 0) + 1
    if attempts > keyed.MAX_ATTEMPTS:
        return _dead("Too many keys were tried on it.", status=429)
    pasted = _pasted(await request.body())
    if pasted is None:
        return _form(cls, workspace, info["name"], "Paste the API key on its own, with no spaces.", status=400)
    store.put(cls.KIND, info["name"], info["connection_id"], {**meta, "attempts": attempts})
    try:
        code, found = cls.probe(pasted)
    except httpx.HTTPError:
        code, found = 0, {}
    if code in (401, 403):
        return _form(cls, workspace, info["name"], f"{cls.APP} refused this key. Copy it again and paste the whole key.",
                     status=400)
    if code != 200:
        return _form(cls, workspace, info["name"], f"{cls.APP} could not be reached to check the key. Nothing was "
                                                   "stored: try again in a minute.", status=502)
    try:
        hint = store.keep_key(info["connection_id"], pasted.reveal())
    except keyvault.VaultError:
        log.warning("provider key not stored: vault unavailable provider=%s", info["provider"])
        return _dead("This connection is not available right now.", status=503)
    kept = {"status": "OK", "connected_at": now(), "key_hint": hint, **found, "return_url": meta.get("return_url") or ""}
    try:
        store.put(cls.KIND, info["name"], info["connection_id"], kept)
    except Exception:
        db.rollback()
        store.drop_key(info["connection_id"])
        raise
    back = str(kept["return_url"])
    parts = urlsplit(back)
    if back and (parts.scheme, parts.netloc) in return_origins():
        return RedirectResponse(back, status_code=303, headers=_HEADERS)
    return _done(cls.APP, workspace, info["name"], cls.KEY_DOES)
