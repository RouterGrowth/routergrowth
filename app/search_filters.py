"""Domain and date filters for web.search, kept whichever provider answers."""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from urllib.parse import urlparse

from .adapters.base import Outcome
from .errors import err

CAPABILITIES = {"web.search"}
MAX_DOMAINS = 10
SITE_RE = re.compile(r"(?<![\w-])site:(\S+)", re.IGNORECASE)
DATE_OP_RE = re.compile(r"(?<![\w-])(after|before):(\d{4}-\d{2}-\d{2})\b", re.IGNORECASE)
HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z0-9-]{2,63}$")
UPSTREAM = {"exa": "native", "dataforseo": "query_operators", "apify": "query_operators",
            "firecrawl": "query_operators"}


@dataclass
class Filters:
    query: str
    domains: list[str] = field(default_factory=list)
    start: date | None = None
    end: date | None = None

    def __bool__(self) -> bool:
        return bool(self.domains or self.start or self.end)


def _domain(value) -> str:
    s = str(value or "").strip().lower()
    if "://" in s:
        s = urlparse(s).netloc
    s = s.split("/")[0].split(":")[0].strip(".")
    s = s[4:] if s.startswith("www.") else s
    s = s[2:] if s.startswith("*.") else s
    if not HOST_RE.match(s):
        raise err("invalid_request", f"include_domains: {value!r} is not a domain (use a host such as ssc.spaceforce.mil).",
                  {"field": "include_domains", "rejected": value})
    return s


def _date(name: str, value) -> date | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise err("invalid_request", f"{name} must be a date as YYYY-MM-DD; got {value!r}.",
                  {"field": name, "rejected": value})


def parse(capability: str, payload: dict) -> Filters | None:
    """The filters a web.search input asks for, from its fields and from the
    site:/after:/before: operators in its query. None when it asks for none.
    Raises invalid_request on a malformed domain or date."""
    if capability not in CAPABILITIES:
        return None
    query = str(payload.get("query") or "")
    raw = payload.get("include_domains")
    if not isinstance(raw or [], (list, str)):
        raise err("invalid_request", "include_domains must be a list of domains.", {"field": "include_domains"})
    raw = [raw] if isinstance(raw, str) else list(raw or [])
    raw += SITE_RE.findall(query)
    domains = list(dict.fromkeys(_domain(d) for d in raw if str(d).strip()))
    if len(domains) > MAX_DOMAINS:
        raise err("invalid_request", f"include_domains takes up to {MAX_DOMAINS} domains; got {len(domains)}.",
                  {"field": "include_domains"})
    start, end = _date("start_date", payload.get("start_date")), _date("end_date", payload.get("end_date"))
    for op, value in DATE_OP_RE.findall(query):
        d = _date(f"{op.lower()}: in query", value)
        if op.lower() == "after":
            start = start or d
        else:
            end = end or d
    if start and end and start > end:
        raise err("invalid_request", f"start_date {start} is after end_date {end}.", {"field": "start_date"})
    clean = " ".join(DATE_OP_RE.sub(" ", SITE_RE.sub(" ", query)).split())
    f = Filters(query=clean, domains=domains, start=start, end=end)
    return f if f else None


def google_query(payload: dict, max_len: int | None = None) -> str:
    """The query for a Google-backed route: the words (cut to max_len, never
    the operators), then (site:a OR site:b) and after:/before: a day wide of
    the range so the boundary days survive Google's exclusive bounds."""
    f = parse("web.search", payload)
    if f is None:
        q = str(payload.get("query") or "").strip()
        return q[:max_len] if max_len else q
    words = f.query[:max_len] if max_len else f.query
    ops = []
    if f.domains:
        sites = [f"site:{d}" for d in f.domains]
        ops.append(sites[0] if len(sites) == 1 else "(" + " OR ".join(sites) + ")")
    if f.start:
        ops.append(f"after:{(f.start - timedelta(days=1)).isoformat()}")
    if f.end:
        ops.append(f"before:{(f.end + timedelta(days=1)).isoformat()}")
    return " ".join([words, *ops]).strip()


def on_domain(url: str, domains: list[str]) -> bool:
    host = urlparse(str(url or "")).netloc.lower().split(":")[0]
    host = host[4:] if host.startswith("www.") else host
    return any(host == d or host.endswith("." + d) for d in domains)


def _result_date(row: dict) -> date | None:
    value = str(row.get("published_at") or row.get("date") or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        pass
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def apply(result: dict, f: Filters, provider: str | None) -> dict:
    """result with the off-domain and out-of-range rows taken out, and a
    filters block that says what was asked, how the route applied it, and
    what the screen removed. A row without a date is kept and counted."""
    kept, off_domain, out_of_range, undated = [], 0, 0, 0
    for row in result.get("results") or []:
        if f.domains and not on_domain(row.get("url"), f.domains):
            off_domain += 1
            continue
        if f.start or f.end:
            d = _result_date(row)
            if d is None:
                undated += 1
            elif (f.start and d < f.start) or (f.end and d > f.end):
                out_of_range += 1
                continue
        kept.append(row)
    block = {"include_domains": f.domains, "start_date": f.start.isoformat() if f.start else None,
             "end_date": f.end.isoformat() if f.end else None,
             "upstream": UPSTREAM.get(provider or "", "screened_only"),
             "removed_off_domain": off_domain, "removed_out_of_range": out_of_range}
    if f.start or f.end:
        block["kept_undated"] = undated
    return {**result, "results": kept, "provider_items": len(kept), "filters": block}


def screen(adapter, capability: str, response, f: Filters, outcome: Outcome, provider: str) -> Outcome:
    """A succeeded answer whose every result falls outside the filters is a
    free no_match, so the waterfall tries the next provider."""
    try:
        screened = apply(adapter.normalize(capability, response), f, provider)
    except Exception:
        return outcome
    if screened["results"]:
        return outcome
    b = screened["filters"]
    return Outcome("no_match", billable=False,
                   detail=f"{provider} returned {b['removed_off_domain'] + b['removed_out_of_range']} results, "
                          f"none inside the requested domains and dates")


def miss_note(f: Filters) -> str:
    parts = []
    if f.domains:
        parts.append("on " + ", ".join(f.domains))
    if f.start or f.end:
        parts.append(f"dated {f.start or '...'} to {f.end or '...'}")
    return (f"Results outside the filters ({' and '.join(parts)}) were removed, and none remained. "
            "Check the domain spelling, widen the dates, or pin routing.provider exa, which filters by domain and "
            "date at the source.")
