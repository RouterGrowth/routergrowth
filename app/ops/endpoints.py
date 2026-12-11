"""Sync the raw endpoint registry from provider catalogs, and read its usage."""

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import func

from ..catalog.endpoint_manifests import MANIFESTS
from ..db import SessionLocal
from ..endpoints import RAW_PROVIDERS, actor_schema_to_spec, strip_html, upsert
from ..models import ApiRun, ProviderEndpoint

DATAFORSEO_SPEC_URL = "https://raw.githubusercontent.com/dataforseo/OpenApiDocumentation/master/openapi_specification.yaml"
SPEC_URLS = {
    "tikhub": "https://api.tikhub.io/openapi.json",
    "exa": "https://api.exa.ai/openapi.json",
    "firecrawl": "https://raw.githubusercontent.com/mendableai/firecrawl/main/apps/api/v1-openapi.json",
}
APIFY_STORE = "https://api.apify.com/v2/store"


def _load(url_or_path: str | None, default_url: str, yaml_: bool = False):
    src = url_or_path or default_url
    if src.startswith("http"):
        text = httpx.get(src, timeout=120, follow_redirects=True).text
    else:
        text = open(src).read()
    if yaml_:
        import yaml
        return yaml.load(text, Loader=yaml.BaseLoader)
    return json.loads(text)


def _camel_to_words(s: str) -> str:
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s)
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", s)
    return s.replace("_", " ").strip()


def _schema_props(schema: dict, comps: dict, depth: int = 0) -> tuple[dict, list[str]]:
    """Flatten an OpenAPI request schema into {name: {type, description, ...}}
    plus the required names. One level of $ref/oneOf/allOf is followed."""
    if not isinstance(schema, dict) or depth > 3:
        return {}, []
    if "$ref" in schema:
        return _schema_props(comps.get(schema["$ref"].split("/")[-1], {}), comps, depth + 1)
    for key in ("oneOf", "anyOf", "allOf"):
        if schema.get(key):
            props, req = {}, []
            for sub in schema[key]:
                p, r = _schema_props(sub, comps, depth + 1)
                props.update(p)
                req += r
            if props:
                return props, sorted(set(req))
    if schema.get("type") == "array" and schema.get("items"):
        return _schema_props(schema["items"], comps, depth + 1)
    props = {}
    for name, p in (schema.get("properties") or {}).items():
        if not isinstance(p, dict):
            continue
        if "$ref" in p:
            p = comps.get(p["$ref"].split("/")[-1], p)
        entry = {"type": p.get("type") or ("object" if p.get("properties") else "string")}
        desc = strip_html(p.get("description"), 240)
        if desc:
            entry["description"] = desc
        for k in ("enum", "default", "example", "format"):
            if k in p and p[k] not in (None, ""):
                entry[k] = p[k]
        props[name] = entry
    required = list(schema.get("required") or [])
    return props, required


def _mark_hidden(db, provider: str, seen: set[str]) -> int:
    rows = db.query(ProviderEndpoint).filter(ProviderEndpoint.provider == provider,
                                             ProviderEndpoint.status == "active").all()
    n = 0
    for row in rows:
        if row.endpoint not in seen:
            row.status = "hidden"
            n += 1
    return n


DFS_GROUP_ESTIMATE = {
    "serp": 3_000, "dataforseo_labs": 20_000, "backlinks": 25_000, "on_page": 2_000,
    "domain_analytics": 15_000, "keywords_data": 60_000, "business_data": 5_000,
    "merchant": 3_000, "app_data": 3_000, "content_analysis": 20_000, "ai_optimization": 60_000,
}
DFS_PATH_ESTIMATE = {
    "/v3/ai_optimization/llm_mentions": 110_000,
    "/v3/ai_optimization/ai_keyword_data": 12_000,
    "/v3/ai_optimization/perplexity": 15_000,
    "/v3/ai_optimization/chat_gpt": 40_000,
    "/v3/on_page/instant_pages": 2_000,
}
_DFS_ASYNC = ("/task_post", "/task_get", "/tasks_ready", "/tasks_fixed", "/id_list", "/errors",
              "/pingback", "/postback", "/user_data", "/screenshot", "/raw_html", "/summary/",
              "/pages", "/resources", "/duplicate", "/links", "/redirect", "/non_indexable",
              "/waterfall", "/keyword_density", "/microdata", "/force_stop")


def _dfs_estimate(path: str) -> int | None:
    for prefix, est in DFS_PATH_ESTIMATE.items():
        if path.startswith(prefix):
            return est
    group = path.strip("/").split("/")[1] if path.count("/") >= 2 else ""
    return DFS_GROUP_ESTIMATE.get(group)


def sync_dataforseo(db, file: str | None = None) -> dict:
    spec = _load(file, DATAFORSEO_SPEC_URL, yaml_=True)
    comps = (spec.get("components") or {}).get("schemas") or {}
    seen, n = set(), 0
    for path, methods in (spec.get("paths") or {}).items():
        if path.startswith("/v3/appendix"):
            continue
        for method, op in methods.items():
            if method not in ("get", "post") or not isinstance(op, dict):
                continue
            is_live = "/live" in path or "/instant_pages" in path
            if method == "post" and not is_live:
                continue
            if method == "get" and any(x in path for x in _DFS_ASYNC):
                continue
            group = path.strip("/").split("/")[1]
            op_id = op.get("operationId") or path.strip("/").replace("/", " ")
            title = f"{group.replace('_', ' ').title()}: {_camel_to_words(op_id)}"
            tags = sorted({group, *(t.lower() for t in (op.get("tags") or [])),
                           *[seg for seg in path.strip("/").split("/")[2:] if "{" not in seg and seg not in ("live", "advanced", "regular")]})
            path_params, query_params = {}, {}
            for prm in op.get("parameters") or []:
                if not isinstance(prm, dict):
                    continue
                entry = {"type": (prm.get("schema") or {}).get("type", "string"),
                         "description": strip_html(prm.get("description"), 200)}
                (path_params if prm.get("in") == "path" else query_params)[prm.get("name", "")] = entry
            body, body_type, example = None, None, None
            if method == "post":
                schema = (((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {}).get("schema") or {}
                props, required = _schema_props(schema, comps)
                required = required or [k for k, v in props.items()
                                        if "required field" in (v.get("description") or "").lower()
                                        and "if you" not in (v.get("description") or "").lower()]
                body = {"type": "object", "properties": props, "required": required}
                body_type = "task"
                ex = schema.get("example")
                if isinstance(ex, list) and ex:
                    example = ex[0]
                elif isinstance(ex, dict):
                    example = ex
            est = _dfs_estimate(path) if method == "post" else 0
            cost = ({"model": "per_task", "estimate_micro": est, "source": "provisional",
                     "note": "the provider reports the exact cost of every task; that measured cost settles"}
                    if method == "post" else
                    {"model": "free", "estimate_micro": 0, "source": "provider_rate_card", "note": "reference data, free"})
            upsert(db, "dataforseo", path, method=method.upper(), title=title,
                   description=strip_html(op.get("description"), 400), tags=tags,
                   input={"pathParams": path_params, "queryParams": query_params, "body": body, "bodyType": body_type},
                   example=example, cost=cost, meta={"operation_id": op_id, "group": group}, source="openapi", status="active")
            seen.add(path)
            n += 1
    hidden = _mark_hidden(db, "dataforseo", seen)
    db.commit()
    return {"provider": "dataforseo", "upserted": n, "hidden": hidden}


def _apify_cost(pricing: dict) -> dict:
    model = (pricing or {}).get("pricingModel")
    if model == "PAY_PER_EVENT":
        events = {}
        primary = None
        for key, ev in ((pricing.get("pricingPerEvent") or {}).get("actorChargeEvents") or {}).items():
            tiers = ev.get("eventTieredPricingUsd") or {}
            prices = [t.get("tieredEventPriceUsd") for t in tiers.values() if isinstance(t, dict) and t.get("tieredEventPriceUsd") is not None]
            if not prices:
                continue
            price = round(min(prices) * 1_000_000)
            events[key] = {"title": ev.get("eventTitle"), "price_micro": price, "one_time": bool(ev.get("isOneTimeEvent"))}
            if ev.get("isPrimaryEvent") or primary is None:
                primary = price
        return {"model": "per_event", "estimate_micro": None, "per_result_micro": primary, "events": events,
                "source": "provider_rate_card",
                "note": "pay per event (usually per dataset item); max_cost is passed to Apify as maxTotalChargeUsd"}
    if model == "FREE":
        return {"model": "compute", "estimate_micro": None, "per_result_micro": None, "source": "provider_rate_card",
                "note": "free actor: you pay Apify compute for the run, reported as usageTotalUsd and settled on that measured cost after the run"}
    return {"model": "unknown", "estimate_micro": None, "per_result_micro": None, "source": "provisional",
            "note": f"pricing model {model}"}


def sync_apify(db, min_users: int = 5, schemas: int = 0, max_pages: int = 60) -> dict:
    seen, n, offset, complete = set(), 0, 0, False
    candidates: list[tuple[int, str]] = []
    for _ in range(max_pages):
        r = httpx.get(APIFY_STORE, params={"limit": 1000, "offset": offset, "allowsAgenticUsers": "true",
                                           "sortBy": "popularity"}, timeout=120)
        r.raise_for_status()
        data = r.json().get("data") or {}
        items = data.get("items") or []
        for it in items:
            pricing = it.get("currentPricingInfo") or {}
            stats = it.get("stats") or {}
            if pricing.get("pricingModel") not in ("PAY_PER_EVENT", "FREE"):
                continue
            if (it.get("notice") or "NONE") != "NONE" or it.get("isDeprecated"):
                continue
            users30 = int(stats.get("totalUsers30Days") or 0)
            if users30 < min_users:
                continue
            endpoint = f"/{it['username']}/{it['name']}"
            runs30 = stats.get("publicActorRunStats30Days") or {}
            upsert(db, "apify", endpoint, method="POST", title=it.get("title") or it.get("name"),
                   description=strip_html(it.get("description"), 400),
                   tags=sorted({c.lower().replace("_", " ") for c in (it.get("categories") or [])} | {"apify", "actor"}),
                   input=None, example=None, cost=_apify_cost(pricing),
                   meta={"actor_id": it.get("id"), "pricing_model": pricing.get("pricingModel"),
                         "rating": it.get("actorReviewRating"), "reviews": it.get("actorReviewCount"),
                         "users_30d": users30, "url": it.get("url"),
                         "stats": {"SUCCEEDED": runs30.get("SUCCEEDED"), "FAILED": runs30.get("FAILED"),
                                   "ABORTED": runs30.get("ABORTED"), "TIMED-OUT": runs30.get("TIMED-OUT"),
                                   "TOTAL": runs30.get("TOTAL")}},
                   source="store", status="active")
            seen.add(endpoint)
            candidates.append((users30, endpoint))
            n += 1
        db.commit()
        offset += len(items)
        if not items or offset >= int(data.get("total") or 0):
            complete = True
            break
    hidden = _mark_hidden(db, "apify", seen) if complete else 0
    fetched = 0
    if schemas:
        for _, endpoint in sorted(candidates, reverse=True)[:schemas]:
            row = db.query(ProviderEndpoint).filter_by(provider="apify", endpoint=endpoint).first()
            if row is None or row.input is not None:
                continue
            try:
                rr = httpx.get(f"{RAW_PROVIDERS['apify']['base']}/acts/{endpoint.strip('/').replace('/', '~', 1)}/builds/default", timeout=30)
                raw = (rr.json().get("data") or {}).get("inputSchema") if rr.status_code < 400 else None
                if raw:
                    row.input = actor_schema_to_spec(json.loads(raw) if isinstance(raw, str) else raw)
                    ex = {k: v.get("prefill", v.get("default")) for k, v in row.input["body"]["properties"].items()
                          if v.get("prefill") is not None or v.get("default") is not None}
                    row.example = ex or None
                    fetched += 1
            except (httpx.HTTPError, ValueError):
                continue
        db.commit()
    return {"provider": "apify", "upserted": n, "hidden": hidden, "schemas": fetched, "complete": complete}


OPENAPI_RULES = {
    "tikhub": {"methods": {"get", "post"},
               "exclude_prefix": ("/api/v1/tikhub/", "/api/v1/health", "/api/v1/temp_mail"),
               "estimate_micro": 0, "note": "about $0.0015 per call on the platform plan"},
    "exa": {"methods": {"post"}, "include": {"/search": 5_000, "/contents": 2_000, "/findSimilar": 5_000, "/answer": 10_000},
            "note": "per request, plus per page for contents"},
    "firecrawl": {"methods": {"post"}, "include": {"/scrape": 2_000, "/search": 4_000, "/map": 2_000},
                  "note": "1 credit per page, 2 per search result page"},
}


def sync_openapi(db, provider: str, file: str | None = None) -> dict:
    rules = OPENAPI_RULES[provider]
    spec = _load(file, SPEC_URLS[provider])
    comps = (spec.get("components") or {}).get("schemas") or {}
    seen, n = set(), 0
    for path, methods in (spec.get("paths") or {}).items():
        for method, op in methods.items():
            if method not in rules["methods"] or not isinstance(op, dict):
                continue
            if "include" in rules and path not in rules["include"]:
                continue
            if any(path.startswith(p) for p in rules.get("exclude_prefix", ())):
                continue
            summary = op.get("summary") or ""
            if " / " in summary:
                summary = summary.split(" / ", 1)[1]
            title = summary.strip() or _camel_to_words(op.get("operationId") or path.strip("/").replace("/", " "))
            tags = sorted({*(t.lower() for t in (op.get("tags") or [])),
                           *[seg for seg in path.strip("/").split("/") if "{" not in seg and seg not in ("api", "v1", "v2", "web", "app")]})
            path_params, query_params = {}, {}
            for prm in op.get("parameters") or []:
                if "$ref" in prm:
                    prm = ((spec.get("components") or {}).get("parameters") or {}).get(prm["$ref"].split("/")[-1], {})
                if not isinstance(prm, dict) or not prm.get("name"):
                    continue
                sch = prm.get("schema") or {}
                entry = {"type": sch.get("type", "string")}
                desc = strip_html(prm.get("description"), 200)
                if desc:
                    entry["description"] = desc
                if prm.get("required"):
                    entry["required"] = True
                if "default" in sch:
                    entry["default"] = sch["default"]
                (path_params if prm.get("in") == "path" else query_params)[prm["name"]] = entry
            body, body_type, example = None, None, None
            content = ((op.get("requestBody") or {}).get("content") or {})
            schema = (content.get("application/json") or {}).get("schema")
            if schema:
                props, required = _schema_props(schema, comps)
                body, body_type = {"type": "object", "properties": props, "required": required}, "json"
                ex = (content.get("application/json") or {}).get("example") or schema.get("example")
                example = ex if isinstance(ex, dict) else None
            if example is None and query_params:
                example = {k: v.get("default") for k, v in query_params.items() if v.get("required") and v.get("default") is not None} or None
            est = rules["include"][path] if "include" in rules else rules.get("estimate_micro")
            cost = {"model": "per_request", "estimate_micro": est, "per_result_micro": None,
                    "source": "provisional", "note": rules.get("note", "")}
            upsert(db, provider, path, method=method.upper(), title=title[:160],
                   description=strip_html(op.get("description") or summary, 400), tags=tags,
                   input={"pathParams": path_params, "queryParams": query_params, "body": body, "bodyType": body_type},
                   example=example, cost=cost, meta={"operation_id": op.get("operationId")}, source="openapi", status="active")
            seen.add(path)
            n += 1
    hidden = _mark_hidden(db, provider, seen)
    db.commit()
    return {"provider": provider, "upserted": n, "hidden": hidden}


def sync_manual(db) -> dict:
    out = {}
    for provider, entries in MANIFESTS.items():
        seen = set()
        for e in entries:
            upsert(db, provider, e["endpoint"], method=e["method"], title=e["title"], description=e["description"],
                   tags=e.get("tags") or [], input=e.get("input"), example=e.get("example"), cost=e["cost"],
                   meta={}, source="manual", status="active")
            seen.add(e["endpoint"])
        out[provider] = {"upserted": len(seen), "hidden": _mark_hidden(db, provider, seen)}
    db.commit()
    return out


def status(db) -> list[dict]:
    rows = (db.query(ProviderEndpoint.provider, ProviderEndpoint.status, func.count(ProviderEndpoint.id),
                     func.max(ProviderEndpoint.synced_at))
            .group_by(ProviderEndpoint.provider, ProviderEndpoint.status).all())
    return [{"provider": p, "status": s, "rows": int(n), "synced_at": str(t)[:19]} for p, s, n, t in rows]


def usage(db, days: int = 30, limit: int = 40) -> list[dict]:
    """Raw calls per endpoint: what to promote into a routed capability next."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (db.query(ApiRun.provider, ApiRun.endpoint, func.count(ApiRun.id),
                     func.count(func.distinct(ApiRun.organization_id)),
                     func.coalesce(func.sum(ApiRun.charged_micro), 0), func.coalesce(func.sum(ApiRun.provider_cost_micro), 0))
            .filter(ApiRun.endpoint.isnot(None), ApiRun.created_at >= since)
            .group_by(ApiRun.provider, ApiRun.endpoint)
            .order_by(func.count(ApiRun.id).desc()).limit(limit).all())
    return [{"provider": p, "endpoint": e, "runs": int(n), "workspaces": int(w),
             "charged": f"{int(c) / 1e6:.4f}", "cost": f"{int(k) / 1e6:.4f}"} for p, e, n, w, c, k in rows]


def _table(rows: list[dict]) -> str:
    if not rows:
        return "(none)"
    cols = list(rows[0])
    widths = [max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols]
    line = lambda vals: "  ".join(str(v).ljust(w) for v, w in zip(vals, widths))
    return "\n".join([line(cols), line("-" * w for w in widths)] + [line(r.get(c, "") for c in cols) for r in rows])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("provider", choices=["dataforseo", "apify", "tikhub", "exa", "firecrawl", "manual", "composio", "all"])
    s.add_argument("--file")
    s.add_argument("--min-users", type=int, default=5)
    s.add_argument("--schemas", type=int, default=0)
    sub.add_parser("status")
    u = sub.add_parser("usage")
    u.add_argument("--days", type=int, default=30)
    args = ap.parse_args(argv)
    db = SessionLocal()
    try:
        if args.cmd == "status":
            print(_table(status(db)))
        elif args.cmd == "usage":
            print(_table(usage(db, args.days)))
        else:
            targets = (["dataforseo", "apify", "tikhub", "exa", "firecrawl", "manual"]
                       if args.provider == "all" else [args.provider])
            for t in targets:
                if t == "dataforseo":
                    print(sync_dataforseo(db, args.file))
                elif t == "apify":
                    print(sync_apify(db, args.min_users, args.schemas))
                elif t == "manual":
                    print(sync_manual(db))
                elif t == "composio":
                    from .. import composio_actions
                    print(composio_actions.sync(db))
                else:
                    print(sync_openapi(db, t, args.file))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
