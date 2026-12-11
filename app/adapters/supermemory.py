"""Live Supermemory adapter (2026-09-08): agent memory behind learner-1."""

import hashlib
import math
import re
import time
from datetime import datetime

import httpx

from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json

API_BASE = "https://api.supermemory.ai"
TIMEOUT_S = 60

TEXT_TOKEN_USD = 0.0
RICH_TOKEN_USD = 0.0
SEARCH_USD = 0.0
OP_USD = 0.0
URL_TOKENS = 3_000
CHARS_PER_TOKEN = 4

MAX_CONTENT = 200_000
MAX_FACTS = 50
MAX_FACT = 2_000
MAX_MESSAGES = 200
MAX_QUERY = 2_000
MAX_NAMESPACE = 60
MAX_SEARCH = 50
MAX_LIST = 100
MAX_FORGET = 500
DEFAULT_THRESHOLD = 0.6

ENDPOINTS: dict[str, list[str]] = {
    "memory.add": ["/v3/documents", "/v4/conversations", "/v4/memories"],
    "memory.search": ["/v4/search"],
    "memory.profile": ["/v4/profile"],
    "memory.list": ["/v4/memories/list"],
    "memory.forget": ["/v4/memories", "/v4/memories/forget-matching", "/v3/documents/{id}"],
}
VERIFIED: set[str] = set()
PRICING: dict[str, dict[str, int]] = {
    "memory.add": {"base": price(0.0), "per_result": 0},
    "memory.search": {"base": price(SEARCH_USD), "per_result": 0},
    "memory.profile": {"base": price(SEARCH_USD), "per_result": 0},
    "memory.list": {"base": price(0.0), "per_result": 0},
    "memory.forget": {"base": price(OP_USD), "per_result": 0},
}

_SLUG = re.compile(r"[^a-z0-9_-]+")
_CUSTOM_ID = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_CONVERSATION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
_RICH_SUFFIXES = (".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".mp3", ".wav", ".m4a",
                  ".docx", ".pptx", ".xlsx")
_ROLES = ("user", "assistant", "system", "tool")
_MODES = ("memories", "hybrid", "documents")
_SECTIONS = ("static", "dynamic", "buckets")
_SORTS = ("createdAt", "updatedAt")
_ORDERS = ("asc", "desc")


def send(method: str, url: str, **kw) -> httpx.Response:
    """All HTTP goes through here so tests can replace it."""
    return httpx.request(method, url, timeout=TIMEOUT_S, **kw)


def org_prefix(organization_id: str) -> str:
    """A short, stable, collision-free stand-in for the organization id. The
    container tag is the only thing telling two workspaces' memories apart
    inside one Supermemory organization, so truncating the id will not do."""
    return "rg-" + hashlib.sha256(str(organization_id).encode()).hexdigest()[:10]


def namespace_slug(value) -> str:
    """'lead:acme corp' → 'lead-acme-corp'. Empty when nothing usable is left."""
    return _SLUG.sub("-", str(value or "").strip().lower()).strip("-")[:MAX_NAMESPACE].strip("-")


def container_tag(organization_id: str, namespace: str = "") -> str:
    slug = namespace_slug(namespace)
    return f"{org_prefix(organization_id)}-{slug}" if slug else org_prefix(organization_id)


def tokens(text: str) -> int:
    return max(1, math.ceil(len(str(text or "")) / CHARS_PER_TOKEN))


def is_url(value) -> bool:
    return bool(_URL.match(str(value or "").strip()))


def is_rich_url(value: str) -> bool:
    path = str(value or "").split("?", 1)[0].split("#", 1)[0].lower()
    return path.endswith(_RICH_SUFFIXES)


def _messages_text(messages: list) -> str:
    parts = []
    for m in messages or []:
        content = m.get("content") if isinstance(m, dict) else ""
        parts.append(content if isinstance(content, str) else " ".join(
            str(c.get("text", "")) for c in content if isinstance(c, dict)))
    return "\n".join(parts)


def estimate_cost_usd(capability: str, payload: dict) -> float:
    """What Supermemory will meter for this call, from the payload alone."""
    p = payload or {}
    if capability == "memory.add":
        if p.get("content"):
            content = str(p["content"])
            if is_url(content):
                cost = URL_TOKENS * (RICH_TOKEN_USD if is_rich_url(content) else TEXT_TOKEN_USD)
            else:
                cost = tokens(content) * TEXT_TOKEN_USD
            return cost + (OP_USD if p.get("instant") else 0.0)
        if p.get("messages"):
            return tokens(_messages_text(p["messages"])) * TEXT_TOKEN_USD
        facts = p.get("facts") or []
        return sum(tokens(f) for f in facts) * TEXT_TOKEN_USD + OP_USD * len(facts)
    if capability == "memory.search":
        return SEARCH_USD
    if capability == "memory.profile":
        return SEARCH_USD if p.get("query") else 0.0
    if capability == "memory.forget":
        return OP_USD if p.get("query") else 0.0
    return 0.0


def _detail(body: dict) -> str:
    return str(body.get("error") or body.get("details") or body.get("message") or "")[:200]


def _bool(p: dict, key: str, default: bool = False) -> bool:
    v = p.get(key, default)
    if not isinstance(v, bool):
        raise err("invalid_request", f"{key} must be true or false.")
    return v


def _int(p: dict, key: str, default: int, lo: int, hi: int) -> int:
    v = p.get(key, default)
    if isinstance(v, bool) or not isinstance(v, int):
        raise err("invalid_request", f"{key} must be an integer.")
    return min(max(v, lo), hi)


def _text(p: dict, key: str, limit: int, required: bool = False) -> str:
    v = p.get(key)
    if v is None or v == "":
        if required:
            raise err("invalid_request", f"{key} is required.")
        return ""
    if not isinstance(v, str):
        raise err("invalid_request", f"{key} must be a string.")
    v = v.strip()
    if len(v) > limit:
        raise err("invalid_request", f"{key} is too long: {len(v)} characters, at most {limit}.")
    return v


def _metadata(p: dict) -> dict:
    meta = p.get("metadata")
    if meta in (None, {}):
        return {}
    if not isinstance(meta, dict) or len(meta) > 50:
        raise err("invalid_request", "metadata must be an object of up to 50 keys.")
    for k, v in meta.items():
        if not isinstance(k, str) or not isinstance(v, (str, int, float, bool)):
            raise err("invalid_request", "metadata values must be strings, numbers or booleans.")
    return meta


def _strings(items: list, what: str) -> list[str]:
    for s in items or []:
        if not isinstance(s, str):
            raise err("invalid_request", f"{what} must be a list of strings.")
    return [s.strip() for s in items or [] if s.strip()]


class SupermemoryAdapter:
    provider_slug = "supermemory"
    context: dict = {}

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS)

    def _org(self) -> str:
        org = (self.context or {}).get("organization_id")
        if not org:
            raise err("invalid_request", "memory capabilities need an organization context.")
        return str(org)

    def _tag(self, payload: dict) -> str:
        return container_tag(self._org(), payload.get("namespace") or "")

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"supermemory does not serve {capability}.")
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request", f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        unknown = [k for k in payload if k not in schema.get("properties", {})]
        if unknown:
            raise err("invalid_request", f"Unknown input field(s): {', '.join(unknown)}.")
        p = dict(payload)
        if p.get("namespace") is not None:
            if not isinstance(p["namespace"], str):
                raise err("invalid_request", "namespace must be a string such as \"lead:acme\".")
            slug = namespace_slug(p["namespace"])
            if p["namespace"].strip() and not slug:
                raise err("invalid_request", "namespace needs at least one letter or digit.")
            p["namespace"] = slug
        if capability == "memory.add":
            return self._validate_add(p)
        if capability == "memory.search":
            p["query"] = _text(p, "query", MAX_QUERY, required=True)
            p["limit"] = _int(p, "limit", 10, 1, MAX_SEARCH)
            p["mode"] = p.get("mode") or "memories"
            if p["mode"] not in _MODES:
                raise err("invalid_request", f"mode must be one of {', '.join(_MODES)}.")
            self._threshold(p, DEFAULT_THRESHOLD)
            for key in ("rerank", "rewrite", "include_related"):
                p[key] = _bool(p, key)
            return p
        if capability == "memory.profile":
            p["query"] = _text(p, "query", MAX_QUERY)
            sections = p.get("sections")
            if sections is not None:
                if not isinstance(sections, list) or not sections or any(s not in _SECTIONS for s in sections):
                    raise err("invalid_request", f"sections must be a non-empty list drawn from {', '.join(_SECTIONS)}.")
            if p["query"]:
                p["limit"] = _int(p, "limit", 10, 1, MAX_SEARCH)
                self._threshold(p, DEFAULT_THRESHOLD)
            return p
        if capability == "memory.list":
            p["limit"] = _int(p, "limit", 20, 1, MAX_LIST)
            p["page"] = _int(p, "page", 1, 1, 100_000)
            p["sort"] = p.get("sort") or "createdAt"
            p["order"] = p.get("order") or "desc"
            if p["sort"] not in _SORTS or p["order"] not in _ORDERS:
                raise err("invalid_request", "sort must be createdAt or updatedAt; order must be asc or desc.")
            return p
        return self._validate_forget(p)

    @staticmethod
    def _threshold(p: dict, default: float) -> None:
        t = p.get("threshold", default)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 <= t <= 1:
            raise err("invalid_request", "threshold must be a number between 0 and 1.")
        p["threshold"] = float(t)

    def _validate_add(self, p: dict) -> dict:
        given = [k for k in ("content", "messages", "facts") if p.get(k)]
        if len(given) != 1:
            raise err("invalid_request", "Give exactly one of content (text or a URL), messages (a conversation) or facts (a list of statements).")
        p["custom_id"] = _text(p, "custom_id", 100)
        if p["custom_id"] and not _CUSTOM_ID.match(p["custom_id"]):
            raise err("invalid_request", "custom_id may only contain letters, digits, hyphens, underscores and dots.")
        p["metadata"] = _metadata(p)
        p["instant"] = _bool(p, "instant")
        p["static"] = _bool(p, "static")
        date = _text(p, "document_date", 40)
        if date:
            try:
                datetime.fromisoformat(date.replace("Z", "+00:00"))
            except ValueError:
                raise err("invalid_request", "document_date must be YYYY-MM-DD or an ISO 8601 timestamp.") from None
        p["document_date"] = date
        if given == ["content"]:
            p["content"] = _text(p, "content", MAX_CONTENT, required=True)
        elif given == ["messages"]:
            messages = p["messages"]
            if not isinstance(messages, list) or len(messages) > MAX_MESSAGES:
                raise err("invalid_request", f"messages must be a list of up to {MAX_MESSAGES} {{role, content}} objects.")
            clean = []
            for m in messages:
                if not isinstance(m, dict) or m.get("role") not in _ROLES or not isinstance(m.get("content"), str) or not m["content"].strip():
                    raise err("invalid_request", "each message needs a role (user, assistant, system or tool) and a text content.")
                clean.append({"role": m["role"], "content": m["content"]})
            if len(_messages_text(clean)) > MAX_CONTENT:
                raise err("invalid_request", f"messages are too long: at most {MAX_CONTENT} characters in total.")
            p["messages"] = clean
            cid = _text(p, "conversation_id", 100)
            if cid and not _CONVERSATION_ID.match(cid):
                raise err("invalid_request", "conversation_id may only contain letters, digits, hyphens, underscores, dots and colons.")
            p["conversation_id"] = cid or "conv-" + hashlib.sha256(clean[0]["content"].encode()).hexdigest()[:12]
        else:
            facts = p["facts"]
            if not isinstance(facts, list):
                raise err("invalid_request", "facts must be a list of statements.")
            facts = _strings(facts, "facts")
            if not facts or len(facts) > MAX_FACTS or any(len(f) > MAX_FACT for f in facts):
                raise err("invalid_request", f"facts: 1 to {MAX_FACTS} statements of up to {MAX_FACT} characters each.")
            p["facts"] = facts
        return p

    def _validate_forget(self, p: dict) -> dict:
        given = [k for k in ("memory_id", "document_id", "query") if p.get(k)]
        if len(given) != 1:
            raise err("invalid_request", "Give exactly one of memory_id, document_id or query.")
        for key in ("memory_id", "document_id"):
            p[key] = _text(p, key, 200)
        p["query"] = _text(p, "query", MAX_QUERY)
        p["reason"] = _text(p, "reason", 500)
        p["dry_run"] = _bool(p, "dry_run")
        if p["query"]:
            self._threshold(p, 0.5)
            p["max_forget"] = _int(p, "max_forget", 100, 1, MAX_FORGET)
        elif p["dry_run"]:
            raise err("invalid_request", "dry_run only applies to a query; an id names exactly one thing to forget.")
        return p

    def quote(self, capability: str, payload: dict) -> Quote:
        return Quote(price_micro=price(estimate_cost_usd(capability, payload)))

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {get_settings().supermemory_api_key}", "Content-Type": "application/json"}

    def _call(self, method: str, path: str, **kw) -> tuple[int, dict]:
        r = send(method, f"{API_BASE}{path}", headers=self._headers(), **kw)
        return r.status_code, parse_json(r)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        started = time.monotonic()
        tag = self._tag(payload)
        try:
            if capability == "memory.add":
                code, body = self._execute_add(tag, payload)
            elif capability == "memory.search":
                code, body = self._call("POST", "/v4/search", json=self._search_body(tag, payload))
            elif capability == "memory.profile":
                req = {"containerTag": tag}
                if payload.get("query"):
                    req.update({"q": payload["query"], "threshold": payload.get("threshold", DEFAULT_THRESHOLD)})
                if payload.get("sections"):
                    req["include"] = list(payload["sections"])
                code, body = self._call("POST", "/v4/profile", json=req)
            elif capability == "memory.list":
                code, body = self._call("POST", "/v4/memories/list", json={
                    "containerTags": [tag], "limit": payload.get("limit", 20), "page": payload.get("page", 1),
                    "sort": payload.get("sort", "createdAt"), "order": payload.get("order", "desc")})
            else:
                code, body = self._execute_forget(tag, payload)
        except httpx.TimeoutException:
            return RawProviderResponse(408, {"error": "supermemory timed out"}, int((time.monotonic() - started) * 1000))
        return RawProviderResponse(code, body, int((time.monotonic() - started) * 1000))

    @staticmethod
    def _search_body(tag: str, p: dict) -> dict:
        body = {"q": p["query"], "containerTag": tag, "limit": p.get("limit", 10),
                "threshold": p.get("threshold", DEFAULT_THRESHOLD), "searchMode": p.get("mode", "memories"),
                "rerank": bool(p.get("rerank")), "rewriteQuery": bool(p.get("rewrite"))}
        if p.get("include_related"):
            body["include"] = {"relatedMemories": True}
        return body

    def _execute_add(self, tag: str, p: dict) -> tuple[int, dict]:
        meta = p.get("metadata") or {}
        if p.get("content"):
            req = {"content": p["content"], "containerTag": tag}
            if p.get("custom_id"):
                req["customId"] = p["custom_id"]
            if meta:
                req["metadata"] = meta
            if p.get("document_date"):
                req["documentDate"] = p["document_date"]
            if p.get("instant"):
                req["dreaming"] = "instant"
            code, body = self._call("POST", "/v3/documents", json=req)
            return code, {**body, "_mode": "url" if is_url(p["content"]) else "text"}
        if p.get("messages"):
            req = {"conversationId": p["conversation_id"], "messages": p["messages"], "containerTags": [tag]}
            if meta:
                req["metadata"] = meta
            code, body = self._call("POST", "/v4/conversations", json=req)
            return code, {**body, "_mode": "conversation"}
        memories = [{"content": f, "isStatic": bool(p.get("static")), **({"metadata": meta} if meta else {})}
                    for f in p["facts"]]
        code, body = self._call("POST", "/v4/memories", json={"memories": memories, "containerTag": tag})
        if code == 404:
            req = {"content": "\n".join(p["facts"]), "containerTag": tag, "dreaming": "instant"}
            if meta:
                req["metadata"] = meta
            code, body = self._call("POST", "/v3/documents", json=req)
            return code, {**body, "_mode": "facts", "_fallback": "document"}
        return code, {**body, "_mode": "facts"}

    def _execute_forget(self, tag: str, p: dict) -> tuple[int, dict]:
        if p.get("memory_id"):
            req = {"id": p["memory_id"], "containerTag": tag}
            if p.get("reason"):
                req["reason"] = p["reason"]
            code, body = self._call("DELETE", "/v4/memories", json=req)
            return code, {**body, "_mode": "memory"}
        if p.get("document_id"):
            doc_id = p["document_id"]
            code, body = self._call("GET", f"/v3/documents/{doc_id}")
            if code >= 400:
                return code, {**body, "_mode": "document", "_stage": "lookup"}
            if tag not in (body.get("containerTags") or []):
                return 404, {"error": "document not found in this workspace", "_mode": "document", "_stage": "ownership"}
            code, body = self._call("DELETE", f"/v3/documents/{doc_id}")
            return code, {**body, "_mode": "document", "deleted": code < 400, "document_id": doc_id}
        req = {"query": p["query"], "containerTag": tag, "dryRun": bool(p.get("dry_run")),
               "threshold": p.get("threshold", 0.5), "maxForget": p.get("max_forget", 100)}
        if p.get("reason"):
            req["reason"] = p["reason"]
        code, body = self._call("POST", "/v4/memories/forget-matching", json=req)
        return code, {**body, "_mode": "query"}

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        body, code = response.payload, response.status_code
        detail = _detail(body)
        miss = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail=detail or "not found")
        if code == 408:
            return Outcome("provider_timeout", billable=False, detail="supermemory timed out")
        if code == 429:
            return Outcome("provider_rate_limited", billable=False, detail=f"supermemory rate limit: {detail}".strip(": "))
        if code == 402:
            return Outcome("provider_error", billable=False, detail="the platform's Supermemory credits are exhausted")
        if code in (401, 403):
            return Outcome("provider_error", billable=False, detail=f"supermemory rejected the platform credentials: {detail}".strip(": "))
        if code == 404:
            if capability == "memory.forget":
                return Outcome("no_match", billable=False, detail=detail or "nothing to forget")
            return miss
        if code == 409:
            return Outcome("no_match", billable=False, detail=detail or "already forgotten")
        if code >= 400:
            return Outcome("provider_error", billable=False, detail=f"supermemory HTTP {code}: {detail}".strip(": "))
        if capability == "memory.add":
            if body.get("id") or body.get("documentId") or body.get("memories"):
                return Outcome("succeeded", billable=True)
            return Outcome("provider_error", billable=False, detail="supermemory returned no document id")
        if capability == "memory.search":
            return Outcome("succeeded", billable=True) if body.get("results") else Outcome(
                "no_match", billable=bool(billing.get("bill_on_no_match")), detail="no memory matched the query")
        if capability == "memory.profile":
            profile = body.get("profile") or {}
            results = (body.get("searchResults") or {}).get("results") or []
            if profile.get("static") or profile.get("dynamic") or any((profile.get("buckets") or {}).values()) or results:
                return Outcome("succeeded", billable=True)
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")), detail="nothing remembered in this namespace yet")
        if capability == "memory.list":
            return Outcome("succeeded", billable=True) if body.get("memoryEntries") else Outcome(
                "no_match", billable=bool(billing.get("bill_on_no_match")), detail="nothing stored in this namespace yet")
        mode = body.get("_mode")
        if mode == "memory":
            return Outcome("succeeded", billable=True) if body.get("forgotten") else Outcome(
                "provider_error", billable=False, detail="supermemory did not confirm the forget")
        if mode == "document":
            return Outcome("succeeded", billable=True) if body.get("deleted") else Outcome(
                "provider_error", billable=False, detail="supermemory did not confirm the delete")
        if body.get("dryRun"):
            return Outcome("succeeded", billable=True, detail="preview only, nothing forgotten")
        if int(body.get("count") or 0) > 0:
            return Outcome("succeeded", billable=True)
        return Outcome("no_match", billable=False, detail=body.get("summary") or "no memory matched the query")

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int, str]:
        if response.status_code >= 400:
            return 0, "estimated"
        return round(estimate_cost_usd(capability, payload) * 1_000_000), "estimated"

    @staticmethod
    def _result(item: dict) -> dict:
        ctx = item.get("context") or {}
        related = [{"relation": r.get("relation"), "text": r.get("memory")}
                   for key in ("parents", "children", "related") for r in (ctx.get(key) or []) if r.get("memory")]
        out = {"id": item.get("id"), "text": item.get("memory") or item.get("chunk") or "",
               "kind": "memory" if item.get("memory") else "chunk",
               "similarity": round(float(item.get("similarity") or item.get("score") or 0), 3),
               "updated_at": item.get("updatedAt"), "metadata": item.get("metadata") or {},
               "document_ids": [d.get("id") for d in (item.get("documents") or []) if d.get("id")]}
        if related:
            out["related"] = related
        return out

    @staticmethod
    def _entry(m: dict) -> dict:
        return {"id": m.get("id"), "text": m.get("memory"), "static": bool(m.get("isStatic")),
                "forgotten": bool(m.get("isForgotten")), "inferred": bool(m.get("isInference")),
                "version": m.get("version"), "created_at": m.get("createdAt"), "updated_at": m.get("updatedAt"),
                "metadata": m.get("metadata") or {}, "document_ids": list(m.get("documentIds") or [])}

    @staticmethod
    def _context_block(static: list, dynamic: list, buckets: dict, results: list) -> str:
        lines = []
        if static:
            lines += ["Known:"] + [f"- {s}" for s in static]
        if dynamic:
            lines += ["Recent:"] + [f"- {s}" for s in dynamic]
        for key, items in (buckets or {}).items():
            if items:
                lines += [f"{key}:"] + [f"- {s}" for s in items]
        if results:
            lines += ["Relevant now:"] + [f"- {r['text']}" for r in results if r.get("text")]
        return "\n".join(lines)

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        b = response.payload
        if capability == "memory.add":
            mode = b.get("_mode")
            out = {"mode": mode, "document_id": b.get("id") or b.get("documentId"), "status": b.get("status") or "done"}
            if mode == "conversation":
                out["conversation_id"] = b.get("conversationId")
            if mode == "facts" and not b.get("_fallback"):
                out["memories"] = [{"id": m.get("id"), "text": m.get("memory"), "static": bool(m.get("isStatic"))}
                                   for m in (b.get("memories") or [])]
                out["status"] = "done"
            out["next_step"] = ("Searchable now: memory.search or memory.profile." if out["status"] == "done" else
                                "learner-1 is extracting memories; they land in memory.search and memory.profile within a minute or two.")
            return out
        if capability == "memory.search":
            results = [self._result(r) for r in (b.get("results") or []) if isinstance(r, dict)]
            return {"results": results, "count": len(results), "timing_ms": b.get("timing")}
        if capability == "memory.profile":
            profile = b.get("profile") or {}
            static = [s for s in (profile.get("static") or []) if isinstance(s, str)]
            dynamic = [s for s in (profile.get("dynamic") or []) if isinstance(s, str)]
            buckets = {k: [s for s in v if isinstance(s, str)] for k, v in (profile.get("buckets") or {}).items() if isinstance(v, list)}
            results = [self._result(r) for r in ((b.get("searchResults") or {}).get("results") or []) if isinstance(r, dict)]
            out = {"static": static, "dynamic": dynamic, "buckets": buckets, "results": results,
                   "context": self._context_block(static, dynamic, buckets, results),
                   "count": len(static) + len(dynamic) + sum(len(v) for v in buckets.values())}
            return out
        if capability == "memory.list":
            entries = [self._entry(m) for m in (b.get("memoryEntries") or []) if isinstance(m, dict)]
            paging = b.get("pagination") or {}
            return {"memories": entries, "count": len(entries), "page": paging.get("currentPage"),
                    "total": paging.get("totalItems"), "total_pages": paging.get("totalPages")}
        mode = b.get("_mode")
        if mode == "memory":
            return {"forgotten": 1 if b.get("forgotten") else 0, "memory_id": b.get("id"), "dry_run": False}
        if mode == "document":
            return {"forgotten": 1 if b.get("deleted") else 0, "document_id": b.get("document_id"), "dry_run": False}
        items = b.get("forgotten") if not b.get("dryRun") else b.get("candidates")
        memories = [{"id": m.get("id"), "text": m.get("memory"), "score": round(float(m.get("score") or 0), 3)}
                    for m in (items or []) if isinstance(m, dict)]
        return {"forgotten": 0 if b.get("dryRun") else int(b.get("count") or 0), "dry_run": bool(b.get("dryRun")),
                "matched": int(b.get("count") or 0), "summary": b.get("summary") or "", "memories": memories,
                "batch_id": b.get("forgetBatchId")}
