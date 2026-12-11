"""HTML entities in run inputs: an agent sometimes writes "Rothschild &amp; Co"."""

from __future__ import annotations

import html
import re
from html.entities import html5

_ENTITY = re.compile(r"&(#[0-9]{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")

KEEP = frozenset({"html", "content", "schema", "output_schema", "template"})


def _char(m: re.Match) -> str:
    name = m.group(1)
    return html.unescape(m.group(0)) if name[0] == "#" else html5.get(name + ";", m.group(0))


def decode(text: str) -> str:
    """Decoded until nothing changes: the chat app's agent sent "VP R&amp;amp;D"
    (people.search), and one pass left "R&amp;D"."""
    for _ in range(4):
        if "&" not in text:
            break
        decoded = _ENTITY.sub(_char, text)
        if decoded == text:
            break
        text = decoded
    return text


def clean(value, keep: frozenset = KEEP):
    """The payload with entities decoded in every string value, at any depth."""
    if isinstance(value, str):
        return decode(value)
    if isinstance(value, list):
        return [clean(v, keep) for v in value]
    if isinstance(value, dict):
        return {k: v if k in keep else clean(v, keep) for k, v in value.items()}
    return value
