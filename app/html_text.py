"""An HTML email body read as text, and the links in it (2026-11-18)."""

import re
from html.parser import HTMLParser

MAX_HTML = 1_000_000
MAX_LINKS = 100
MAX_URL = 4_000
MAX_LINKS_CHARS = 40_000
MAX_LABEL = 200

_SKIPPED = {"script", "style", "head", "title", "template", "svg", "noscript"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_PARAGRAPH = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "ul", "ol", "table", "hr"}
_LINE = {"div", "tr", "li", "section", "article", "header", "footer", "address", "center", "dl", "dt", "dd",
         "form", "figure", "figcaption", "caption"}
_HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|mso-hide\s*:\s*all", re.I)
_INVISIBLE = re.compile("[​‌‍⁠﻿­͏]")
_HTTP = re.compile(r"https?://", re.I)


def _flat(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


class _Reader(HTMLParser):
    def __init__(self, hide: bool):
        super().__init__(convert_charrefs=True)
        self.hide = hide
        self.hid = False
        self.out: list[str] = []
        self.links: list[dict] = []
        self._by_url: dict[str, dict] = {}
        self._links_chars = 0
        self._skip: list | None = None
        self._a: tuple[str, int] | None = None
        self._pre = 0

    def handle_starttag(self, tag, attrs):
        if self._skip:
            if tag == "body":
                self._skip = None
            elif tag == self._skip[0] and tag not in _VOID:
                self._skip[1] += 1
            return
        a = dict(attrs)
        if tag in _SKIPPED:
            self._skip = [tag, 1]
            return
        if self.hide and _HIDDEN.search(a.get("style") or ""):
            self.hid = True
            if tag not in _VOID:
                self._skip = [tag, 1]
            return
        if tag == "a":
            self._close_link()
            self._a = (re.sub(r"[\t\r\n]", "", a.get("href") or "").strip(), len(self.out))
        elif tag == "br":
            self.out.append("\n")
        elif tag == "img":
            alt = _flat(a.get("alt") or "")
            if alt:
                self.out.append(f" {alt} ")
        elif tag in ("td", "th"):
            self.out.append(" ")
        elif tag in _PARAGRAPH:
            self.out.append("\n\n")
            self._pre += tag == "pre"
        elif tag in _LINE:
            self.out.append("\n- " if tag == "li" else "\n")

    def handle_endtag(self, tag):
        if self._skip:
            if tag == self._skip[0]:
                self._skip[1] -= 1
                if self._skip[1] <= 0:
                    self._skip = None
            return
        if tag == "a":
            self._close_link()
        elif tag in _PARAGRAPH:
            self.out.append("\n\n")
            self._pre = max(0, self._pre - (tag == "pre"))
        elif tag in _LINE and tag != "li":
            self.out.append("\n")

    def handle_data(self, data):
        if self._skip:
            return
        data = _INVISIBLE.sub("", data).replace(" ", " ")
        self.out.append(data if self._pre else re.sub(r"\s+", " ", data))

    def close(self):
        super().close()
        self._close_link()

    def _close_link(self):
        if self._a is None:
            return
        href, start = self._a
        self._a = None
        label = _flat("".join(self.out[start:]))
        del self.out[start:]
        if not _HTTP.match(href):
            self.out.append(label)
            return
        if label.rstrip("/") == href.rstrip("/"):
            label = ""
        self.out.append(f"{label} <{href}>" if label else f"<{href}>")
        known = self._by_url.get(href)
        if known is not None:
            if not known["text"]:
                known["text"] = label[:MAX_LABEL]
            return
        if len(href) > MAX_URL or len(self.links) >= MAX_LINKS or self._links_chars + len(href) > MAX_LINKS_CHARS:
            return
        self._links_chars += len(href)
        self._by_url[href] = {"text": label[:MAX_LABEL], "url": href}
        self.links.append(self._by_url[href])

    def text(self) -> str:
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in "".join(self.out).split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _read(html: str, hide: bool) -> _Reader:
    reader = _Reader(hide)
    try:
        reader.feed(html)
        reader.close()
    except Exception:
        reader._close_link()
    return reader


def html_to_text(html) -> tuple[str, list[dict]]:
    """(text, links) of an HTML body. Links are http(s) only, in document
    order, one row per URL."""
    if not isinstance(html, str) or not html.strip():
        return "", []
    html = html[:MAX_HTML]
    reader = _read(html, hide=True)
    text = reader.text()
    if not text and reader.hid:
        reader = _read(html, hide=False)
        text = reader.text()
    return text, reader.links


def read_body(text, html, max_text: int = 20_000) -> dict:
    """The body fields of one email in full: `text` (the text part, or the
    HTML read as text when there is none, flagged by `text_from_html`) and
    `links` (the http(s) links of the HTML body)."""
    text = text if isinstance(text, str) else ""
    as_text, links = html_to_text(html)
    from_html = not text.strip() and bool(as_text)
    return {"text": (as_text if from_html else text)[:max_text], "text_from_html": from_html, "links": links}
