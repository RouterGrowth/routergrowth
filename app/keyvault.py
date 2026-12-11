"""Customer-supplied provider keys, sealed at rest (2026-12-08)."""
from __future__ import annotations

import base64
import hashlib
import logging
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy.orm import Session

from .adapters.base import Secret
from .config import get_settings
from .models import ProviderKey

log = logging.getLogger(__name__)

VERSION = "v1"
MIN_SECRET = 32
MAX_KEY = 4096
_INFO = b"routergrowth provider keys v1"


class VaultError(Exception):
    """The vault is not configured, or a seal does not open. Never carries key material."""


def _derive(secret: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_INFO).derive(secret.encode())


def _kid(key: bytes) -> str:
    return hashlib.sha256(b"kid:" + key).hexdigest()[:8]


def _keys() -> list[tuple[str, bytes]]:
    """(key id, key) for the current master secret first, then the retired ones."""
    s = get_settings()
    secrets = [s.provider_keys_secret.strip()] + [x.strip() for x in s.provider_keys_secret_old.split(",")]
    out = []
    for secret in secrets:
        if len(secret) >= MIN_SECRET:
            key = _derive(secret)
            out.append((_kid(key), key))
    return out


def configured() -> bool:
    return len(get_settings().provider_keys_secret.strip()) >= MIN_SECRET


def seal(secret: str, aad: str) -> str:
    if not configured():
        raise VaultError("PROVIDER_KEYS_SECRET is not set")
    kid, key = _keys()[0]
    nonce = os.urandom(12)
    box = AESGCM(key).encrypt(nonce, secret.encode(), aad.encode())
    return f"{VERSION}:{kid}:{base64.urlsafe_b64encode(nonce + box).decode()}"


def _open(sealed: str, aad: str) -> tuple[str, bool]:
    """(plaintext, whether the seal was made with a retired master secret)."""
    try:
        version, kid, blob = sealed.split(":", 2)
        raw = base64.urlsafe_b64decode(blob)
    except ValueError:
        raise VaultError("the stored seal is malformed") from None
    if version != VERSION or len(raw) < 12 + 16:
        raise VaultError("the stored seal is malformed")
    keys = _keys()
    for i, (known, key) in enumerate(keys):
        if known != kid:
            continue
        try:
            return AESGCM(key).decrypt(raw[:12], raw[12:], aad.encode()).decode(), i > 0 or not configured()
        except (InvalidTag, UnicodeDecodeError):
            raise VaultError("the stored seal does not open for this connection") from None
    raise VaultError("the stored seal was made with a master secret that is no longer configured")


def unseal(sealed: str, aad: str) -> str:
    return _open(sealed, aad)[0]


def hint(api_key: str) -> str:
    """What a listing may show of a key: its last four characters."""
    return api_key[-4:] if len(api_key) >= 12 else ""


def _aad(organization_id: str, provider: str, connection_id: str) -> str:
    return f"{organization_id}|{provider}|{connection_id}"


def _row(db: Session, organization_id: str, provider: str, connection_id: str) -> ProviderKey | None:
    return db.query(ProviderKey).filter_by(organization_id=organization_id, provider=provider,
                                           connection_id=connection_id).first()


def put(db: Session, organization_id: str, provider: str, connection_id: str, api_key: str) -> str:
    """Seal and store one connection's key, replacing what was there. Returns the hint. Commits."""
    if not api_key or len(api_key) > MAX_KEY:
        raise VaultError("that is not a key")
    sealed = seal(api_key, _aad(organization_id, provider, connection_id))
    row = _row(db, organization_id, provider, connection_id)
    if row is None:
        db.add(ProviderKey(organization_id=organization_id, provider=provider, connection_id=connection_id,
                           sealed=sealed, hint=hint(api_key)))
    else:
        row.sealed, row.hint = sealed, hint(api_key)
    db.commit()
    return hint(api_key)


def get(db: Session, organization_id: str, provider: str, connection_id: str) -> Secret | None:
    """The connection's key, or None when none is stored. VaultError when one is
    stored and cannot be opened."""
    row = _row(db, organization_id, provider, connection_id)
    if row is None:
        return None
    aad = _aad(organization_id, provider, connection_id)
    secret, retired = _open(row.sealed, aad)
    if retired and configured():
        try:
            row.sealed = seal(secret, aad)
            db.commit()
        except Exception:
            db.rollback()
            log.warning("provider key reseal failed org=%s provider=%s", organization_id, provider)
    return Secret(secret)


def drop(db: Session, organization_id: str, provider: str, connection_id: str) -> bool:
    """Delete one connection's key. True when there was one. Commits."""
    row = _row(db, organization_id, provider, connection_id)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True
