"""Discover: one ranked search over capabilities and raw endpoints."""

import math
import re
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from .catalog import CAPABILITIES, PROVIDERS, effective_status, listed_capabilities
from .endpoints import RAW_EXCLUDED, endpoint_payload, raw_status, registry_version, wrapped_by
from .models import ProviderEndpoint

_WORD = re.compile(r"[a-z0-9]+")
K1, B = 1.4, 0.6
FIELD_WEIGHTS = {"name": 4.0, "title": 3.0, "text": 1.2, "tags": 1.6, "provider": 0.8}
KIND_BOOST = {"capability": 1.5, "endpoint": 1.0}

SYNONYMS = {
    "email": ["contact", "find"], "emails": ["contact", "find"], "mail": ["contact"],
    "twitter": ["x"], "tweets": ["x", "posts", "twitter"], "tweet": ["x", "posts", "twitter"],
    "google": ["serp", "search"], "rank": ["serp", "ranked"], "ranking": ["serp", "ranked"],
    "mentions": ["search", "social", "news"], "mention": ["search", "social", "news"],
    "chatgpt": ["aeo", "answer", "chat", "gpt"], "llm": ["aeo", "answer"], "ai": ["aeo", "answer"],
    "perplexity": ["aeo"], "gemini": ["aeo"], "claude": ["aeo"],
    "maps": ["local", "places"], "map": ["local", "places"], "business": ["local", "places", "company"],
    "tech": ["technologies"], "stack": ["technologies"], "technographics": ["technologies"],
    "scrape": ["scrape", "web", "scraper"], "scraper": ["scrape"], "crawl": ["scrape"], "markdown": ["scrape"],
    "firmographics": ["enrich", "company"], "enrichment": ["enrich"],
    "audit": ["page_audit", "audit"], "onpage": ["page_audit"],
    "competitor": ["competitors", "ads"], "competitors": ["competitors"],
    "compete": ["competitors"], "competing": ["competitors"], "competition": ["competitors"],
    "rival": ["competitors"], "rivals": ["competitors"],
    "reviews": ["reviews"], "review": ["reviews"],
    "articles": ["news"], "press": ["news"], "headlines": ["news"],
    "mentioning": ["search", "social"], "mentioned": ["search", "social"],
    "brand": ["search", "social", "answer"], "verify": ["contact"], "verified": ["contact", "verify"],
    "deliverable": ["verify"], "bounce": ["verify"], "work": ["contact"],
    "comments": ["comments"], "replies": ["comments"], "hashtag": ["search"],
    "traffic": ["domain_overview", "ranked"], "authority": ["backlinks", "domain_overview"],
    "links": ["backlinks", "referring"], "link": ["backlinks"], "linking": ["backlinks"],
    "referring": ["backlinks"], "inbound": ["backlinks"],
    "places": ["local"], "local": ["local"], "listing": ["local", "places"],
    "instagram": ["ig"], "youtube": ["video"], "video": ["youtube", "tiktok"],
    "jobs": ["hiring", "job"], "hiring": ["jobs"], "funding": ["financing"],
    "follower": ["followers"], "following": ["followers"], "audience": ["followers"],
    "influencer": ["profile", "search"], "influencers": ["profile", "search"],
    "creator": ["profile", "search"], "creators": ["profile", "search"], "accounts": ["profile", "search"],
    "transcripts": ["transcript"], "subtitles": ["transcript"], "captions": ["transcript"],
    "phone": ["contact", "phone"], "phones": ["contact", "phone"],
    "invitation": ["invite"], "invitations": ["invite"], "inviter": ["invite"],
}


def tokens(text: str) -> list[str]:
    return _WORD.findall(str(text).lower().replace(".", " ").replace("_", " ").replace("-", " ").replace("/", " "))


@dataclass
class Doc:
    kind: str
    key: str
    provider: str | None
    boost: float
    fields: dict[str, list[str]]
    row_id: str | None = None
    tf: dict[str, dict[str, int]] = field(default_factory=dict)
    lengths: dict[str, int] = field(default_factory=dict)


class Index:
    def __init__(self, docs: list[Doc]):
        self.docs = docs
        self.df: dict[str, int] = {}
        self.avg: dict[str, float] = {}
        totals: dict[str, int] = {}
        for d in docs:
            seen = set()
            for f, words in d.fields.items():
                counts: dict[str, int] = {}
                for w in words:
                    counts[w] = counts.get(w, 0) + 1
                d.tf[f] = counts
                d.lengths[f] = len(words)
                totals[f] = totals.get(f, 0) + len(words)
                seen.update(counts)
            for w in seen:
                self.df[w] = self.df.get(w, 0) + 1
        n = max(len(docs), 1)
        self.avg = {f: totals[f] / n for f in totals}
        self.vocab = sorted(self.df)

    def idf(self, term: str) -> float:
        n, df = len(self.docs), self.df.get(term, 0)
        return math.log(1 + (n - df + 0.5) / (df + 0.5))

    def expand(self, query: str) -> list[tuple[str, float]]:
        terms = tokens(query)
        out: dict[str, float] = {}
        for t in terms:
            out[t] = max(out.get(t, 0), 1.0)
            for s in SYNONYMS.get(t, []):
                out[s] = max(out.get(s, 0), 0.5)
            if len(t) >= 4:
                for w in self.vocab:
                    if w != t and len(w) >= 4 and (w.startswith(t) or t.startswith(w)) and abs(len(w) - len(t)) <= 3:
                        out[w] = max(out.get(w, 0), 0.6)
        return list(out.items())

    def score(self, d: Doc, terms: list[tuple[str, float]]) -> float:
        s = 0.0
        for t, w in terms:
            idf = self.idf(t)
            if idf <= 0:
                continue
            for f, fw in FIELD_WEIGHTS.items():
                tf = d.tf.get(f, {}).get(t, 0)
                if not tf:
                    continue
                avg = self.avg.get(f) or 1.0
                norm = tf * (K1 + 1) / (tf + K1 * (1 - B + B * d.lengths.get(f, 0) / avg))
                s += fw * w * idf * norm
        return s


_cache: dict = {"version": None, "index": None}


def _capability_docs() -> list[Doc]:
    docs = []
    for slug, cap in listed_capabilities().items():
        offers = [o["provider"] for o in cap.get("offers", [])]
        platforms = [p for o in offers for p in _platforms(o, slug)]
        live = effective_status(slug) == "live"
        docs.append(Doc(kind="capability", key=slug, provider=None,
                        boost=KIND_BOOST["capability"] * (1.15 if live else 1.0),
                        fields={"name": tokens(slug) + tokens(slug.split(".")[-1]),
                                "title": tokens(cap.get("title", "")),
                                "text": tokens(cap.get("summary", "")),
                                "tags": tokens(cap.get("category", "")) + platforms,
                                "provider": [w for o in offers for w in tokens(o)]}))
    return docs


def _platforms(provider: str, slug: str) -> list[str]:
    from .adapters import wired_platforms
    try:
        return [w for p in wired_platforms(provider, slug) for w in tokens(p)]
    except Exception:
        return []


def _endpoint_docs(db: Session) -> list[Doc]:
    docs = []
    rows = (db.query(ProviderEndpoint.id, ProviderEndpoint.provider, ProviderEndpoint.endpoint,
                     ProviderEndpoint.title, ProviderEndpoint.description, ProviderEndpoint.tags)
            .filter(ProviderEndpoint.status == "active").all())
    for id_, provider, endpoint, title, description, tags in rows:
        if provider in RAW_EXCLUDED:
            continue
        live = raw_status(provider) == "live"
        pname = (PROVIDERS.get(provider) or {}).get("name", provider)
        docs.append(Doc(kind="endpoint", key=f"{provider} {endpoint}", provider=provider, row_id=id_,
                        boost=KIND_BOOST["endpoint"] * (1.15 if live else 0.85),
                        fields={"name": tokens(endpoint), "title": tokens(title or ""),
                                "text": tokens(description or "")[:120],
                                "tags": [w for t in (tags or []) for w in tokens(t)],
                                "provider": tokens(provider) + tokens(pname)}))
    return docs


def index(db: Session) -> Index:
    version = (registry_version(db), tuple(effective_status(s) for s in CAPABILITIES))
    if _cache["index"] is None or _cache["version"] != version:
        _cache["index"] = Index(_capability_docs() + _endpoint_docs(db))
        _cache["version"] = version
    return _cache["index"]


def search(db: Session, query: str, limit: int = 10, *, kinds: set[str] | None = None,
           provider: str | None = None) -> dict:
    idx = index(db)
    terms = idx.expand(query)
    scored = []
    for d in idx.docs:
        if kinds and d.kind not in kinds:
            continue
        if provider and d.provider != provider and d.kind == "endpoint":
            continue
        if provider and d.kind == "capability" and provider not in d.fields["provider"]:
            continue
        s = idx.score(d, terms) if terms else (1.0 if not provider or d.kind == "endpoint" else 0.0)
        if s > 0:
            scored.append((s * d.boost, s, d))
    by_cap = {d.key: i for i, (_, _, d) in enumerate(scored) if d.kind == "capability"}
    for i, (final, raw, d) in enumerate(scored):
        if d.kind != "endpoint":
            continue
        for cap in wrapped_by(d.provider, d.key.split(" ", 1)[1]):
            j = by_cap.get(cap)
            if j is not None and effective_status(cap) == "live" and scored[j][0] < final:
                scored[j] = (final * 1.01, max(scored[j][1], raw), scored[j][2])
    scored.sort(key=lambda x: (-x[0], x[2].kind != "capability", x[2].key))
    top = scored[0][1] if scored else 1.0
    items = []
    for _, raw, d in scored[:limit]:
        items.append(_item(db, d, round(min(raw / top, 1.0), 3)))
    return {"items": items, "hints": hints(query, items, provider)}


def _item(db: Session, d: Doc, score: float) -> dict:
    from .api.v1 import capability_payload
    from . import metrics
    if d.kind == "capability":
        p = capability_payload(d.key, db=db)
        live_providers = p["live_providers"]
        health = metrics.health(db, live_providers[0], capability=d.key) if live_providers else metrics.unknown_health()
        return {"kind": "capability", "capability": d.key, "title": p["title"], "description": p["description"],
                "status": p["status"], "providers": p["providers"], "live_providers": live_providers,
                "platforms": p["platforms"], "starting_price": p["starting_price"], "health": health,
                "score": score, "hint": f"routergrowth inspect -c {d.key}"}
    row = db.get(ProviderEndpoint, d.row_id)
    body = endpoint_payload(db, row)
    body.update({"score": score, "hint": f"routergrowth inspect -p {row.provider} -e {row.endpoint}"})
    return body


def hints(query: str, items: list[dict], provider: str | None = None) -> list[str]:
    out = []
    if not items:
        out.append("No match. Try a shorter noun phrase (\"tiktok comments\", \"domain backlinks\", "
                   "\"google maps reviews\") or a provider name; discover searches capabilities and raw provider endpoints.")
        out.append("Still nothing that does the job? Report it once with feedback, type missing_capability, saying what "
                   "you are trying to do (free: POST /feedback, or the MCP feedback tool).")
        return out
    endpoints = [i for i in items if i["kind"] == "endpoint"]
    caps = [i for i in items if i["kind"] == "capability"]
    for e in endpoints[:3]:
        if e.get("wrapped_by"):
            out.append(f"{e['provider']} {e['endpoint']} is wrapped by {', '.join(e['wrapped_by'])}: normalized output, "
                       "a quote before the run, failover. Prefer the capability unless you need the raw fields.")
            break
    if endpoints:
        out.append("Raw endpoints return the provider's own payload and settle after the run on the provider's measured cost, "
                   "never above your max_cost. inspect one before running it.")
        if any(e["status"] == "ready" for e in endpoints):
            out.append("Some endpoints are listed as ready: their provider account is not open yet, so they cannot run today.")
    if caps and not endpoints:
        out.append("Every result is a routed capability: inspect shows the exact price, then run with max_cost.")
    if any(c.get("capability") == "people.search" for c in caps):
        from .usage_guidance import capability_hints
        out.extend(capability_hints("people.search"))
    qt = set(tokens(query))
    for slug, p in PROVIDERS.items():
        if slug in qt or set(tokens(p.get("name", ""))) <= qt and tokens(p.get("name", "")):
            out.append(f"Looking for one provider? /v1/catalog/providers/{slug}/endpoints lists everything {p['name']} serves raw.")
            break
    return out
