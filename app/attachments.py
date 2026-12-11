"""File attachments on outbound sends (2026-10-08). email.send takes an
optional `attachments` array; each item names a file and carries it either
as `data_base64` (inline, in the request) or as `url` (a public https URL the
provider downloads itself). This module owns the shape, the caps and the
redaction; the adapters only translate the normalized items to their
provider's format. Built for email.send on AgentMail; linkedin.message (Unipile, multipart
binary, 2026-10-27) reuses it and fetches url items itself with content(),
since Unipile takes the bytes, not a link."""

import base64
import binascii
import ipaddress
import mimetypes
import re
import socket
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import err

MAX_FILES = 10
MAX_TOTAL_BYTES = 10 * 1024 * 1024
MAX_INLINE_BYTES = 4 * 1024 * 1024
MAX_URL_LENGTH = 2000
DEFAULT_CONTENT_TYPE = "application/octet-stream"

_FILENAME = re.compile(r"^[^/\\\x00-\x1f\x7f]{1,255}$")
_CONTENT_TYPE = re.compile(r"^[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+$", re.I)
_BASE64 = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")


def decoded_size(b64: str) -> int:
    """Bytes a base64 string decodes to, computed from its length: a cheap
    refusal before decoding a payload that is over the cap anyway."""
    n = len(b64)
    if n == 0:
        return 0
    return n * 3 // 4 - (n - len(b64.rstrip("=")))


def _filename(value, index: int) -> str:
    name = str(value or "").strip()
    if not name or not _FILENAME.match(name) or name in (".", ".."):
        raise err("invalid_request", f"attachments[{index}].filename is required: a plain file name such as \"deck.pdf\" "
                                     f"(no path, at most 255 characters).")
    return name


def _content_type(value, filename: str, index: int) -> str:
    ctype = str(value or "").strip().lower()
    if not ctype:
        guessed, _ = mimetypes.guess_type(filename)
        return guessed or DEFAULT_CONTENT_TYPE
    if not _CONTENT_TYPE.match(ctype) or len(ctype) > 120:
        raise err("invalid_request", f"attachments[{index}].content_type must be a media type such as \"application/pdf\".")
    return ctype


def _url(value, index: int) -> str:
    url = str(value or "").strip()
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host or parts.username or parts.password or len(url) > MAX_URL_LENGTH:
        raise err("invalid_request", f"attachments[{index}].url must be a public https URL without credentials in it "
                                     f"(a pre-signed or redirecting URL works).")
    literal = None
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        pass
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")) or (literal is not None and not literal.is_global):
        raise err("invalid_request", f"attachments[{index}].url must point at a public host; the provider downloads it.")
    return parts.geturl()


def _inline(value, index: int) -> tuple[str, int]:
    if not isinstance(value, str):
        raise err("invalid_request", f"attachments[{index}].data_base64 must be a base64 string.")
    data = re.sub(r"\s+", "", value)
    if not data or not _BASE64.match(data) or len(data) % 4:
        raise err("invalid_request", f"attachments[{index}].data_base64 is not valid base64 (standard alphabet, padded).")
    size = decoded_size(data)
    if size > MAX_INLINE_BYTES:
        raise err("invalid_request", f"attachments[{index}] is {size:,} bytes inline; inline data is capped at "
                                     f"{MAX_INLINE_BYTES // (1024 * 1024)} MB per message. Host the file and pass url instead.")
    try:
        base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise err("invalid_request", f"attachments[{index}].data_base64 is not valid base64 (standard alphabet, padded).")
    return data, size


def validate(value) -> list[dict]:
    """The normalized attachments of a send: [] when none were given, else
    items of {filename, content_type, size_bytes, url | data_base64}.
    Raises invalid_request on anything a provider would reject."""
    if value in (None, [], ""):
        return []
    if not isinstance(value, list) or not all(isinstance(a, dict) for a in value):
        raise err("invalid_request", "attachments must be an array of objects: {filename, content_type, url | data_base64}.")
    if len(value) > MAX_FILES:
        raise err("invalid_request", f"attachments is capped at {MAX_FILES} files per message.")
    out: list[dict] = []
    total = inline_total = 0
    for i, a in enumerate(value):
        filename = _filename(a.get("filename"), i)
        item = {"filename": filename, "content_type": _content_type(a.get("content_type"), filename, i)}
        has_url, has_data = a.get("url") not in (None, ""), a.get("data_base64") not in (None, "")
        if has_url == has_data:
            raise err("invalid_request", f"attachments[{i}] needs exactly one of url (a public https URL) or data_base64 (inline).")
        if has_data:
            item["data_base64"], item["size_bytes"] = _inline(a["data_base64"], i)
            inline_total += item["size_bytes"]
        else:
            item["url"] = _url(a["url"], i)
            declared = a.get("size_bytes")
            if declared is not None:
                if not isinstance(declared, int) or isinstance(declared, bool) or declared < 0:
                    raise err("invalid_request", f"attachments[{i}].size_bytes must be a non-negative integer when given.")
                item["size_bytes"] = declared
            else:
                item["size_bytes"] = 0
        total += item["size_bytes"]
        out.append(item)
    if inline_total > MAX_INLINE_BYTES:
        raise err("invalid_request", f"Inline attachments total {inline_total:,} bytes; the cap is {MAX_INLINE_BYTES // (1024 * 1024)} MB "
                                     f"per message. Host the larger files and pass url instead.")
    if total > MAX_TOTAL_BYTES:
        raise err("invalid_request", f"Attachments total {total:,} bytes; the cap is {MAX_TOTAL_BYTES // (1024 * 1024)} MB per message.")
    return out


def redact(payload: dict) -> dict | None:
    """A copy of a send's input with every inline attachment reduced to its
    byte count, or None when there is nothing inline to drop."""
    items = payload.get("attachments") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not any(isinstance(a, dict) and a.get("data_base64") for a in items):
        return None
    out = []
    for a in items:
        if isinstance(a, dict) and a.get("data_base64"):
            data = a["data_base64"] if isinstance(a["data_base64"], str) else ""
            size = a.get("size_bytes") or decoded_size(re.sub(r"\s+", "", data))
            out.append({**{k: v for k, v in a.items() if k != "data_base64"}, "size_bytes": size, "inline": True, "stored": False})
        else:
            out.append(a)
    return {**payload, "attachments": out}


def redact_run(db, run) -> bool:
    """Drop the inline bytes from a finished run's stored input. True when
    the row changed."""
    redacted = redact(run.input or {})
    if redacted is None:
        return False
    run.input = redacted
    db.commit()
    return True


MAX_REDIRECTS = 3
FETCH_TIMEOUT_S = 20


def _public_host(host: str) -> bool:
    try:
        addresses = [ipaddress.ip_address(info[4][0].split("%", 1)[0]) for info in socket.getaddrinfo(host, 443)]
    except (OSError, ValueError):
        return False
    return bool(addresses) and all(a.is_global for a in addresses)


def content(item: dict, get=None) -> bytes:
    """The bytes of one validated attachment, for a provider that takes the
    file rather than a link. Inline items decode; url items are downloaded
    here: public https only, each redirect re-checked, at most MAX_TOTAL_BYTES."""
    if item.get("data_base64"):
        return base64.b64decode(item["data_base64"])
    get = get or (lambda u: httpx.stream("GET", u, timeout=FETCH_TIMEOUT_S, follow_redirects=False))
    url = item["url"]
    for _ in range(MAX_REDIRECTS + 1):
        _url(url, 0)
        if not _public_host(urlsplit(url).hostname or ""):
            raise err("invalid_request", f"attachment {item['filename']}: the url must resolve to a public address.")
        with get(url) as r:
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                continue
            if r.status_code >= 400:
                raise err("invalid_request", f"attachment {item['filename']}: the url answered HTTP {r.status_code}.")
            data = bytearray()
            for chunk in r.iter_bytes():
                data.extend(chunk)
                if len(data) > MAX_TOTAL_BYTES:
                    raise err("invalid_request", f"attachment {item['filename']} is over {MAX_TOTAL_BYTES // (1024 * 1024)} MB.")
            return bytes(data)
    raise err("invalid_request", f"attachment {item['filename']}: the url redirects more than {MAX_REDIRECTS} times.")
