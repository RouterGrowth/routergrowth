"""Watches: a saved query that answers its reruns with what changed."""

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .catalog import CAPABILITIES
from .models import ApiRun, Watch

RECORD_LISTS: dict[str, str] = {
    "company.jobs": "jobs", "people.search": "people", "news.search": "articles", "web.search": "results",
    "seo.serp": "results", "social.search": "posts", "social.posts": "posts", "social.comments": "comments",
    "reviews.search": "reviews", "ads.search": "ads", "local.places": "places", "company.search": "companies",
    "linkedin.search": "people", "aeo.mentions": "results", "web.extract": "records",
    "social.profile_search": "profiles", "social.followers": "profiles", "funding.rounds": "rounds",
    "technology.changes": "changes", "technology.customers": "customers",
    "funding.companies": "companies", "funding.people": "people", "investor.search": "investors", "investor.people": "people",
}
RAW_RECORD_PATHS: dict[tuple[str, str], list[str]] = {
    ("usajobs", "/search"): ["SearchResult", "SearchResultItems"],
    ("usajobs", "/historicjoa"): ["data"],
    ("usaspending", "/search/spending_by_award/"): ["results"],
    ("usaspending", "/search/spending_by_transaction/"): ["results"],
    ("usaspending", "/search/spending_by_category/{category}/"): ["results"],
    ("grantsgov", "/search2"): ["data", "oppHits"],
    ("federalregister", "/documents.json"): ["results"],
    ("rechercheentreprises", "/search"): ["results"],
    ("bodacc", "/records"): ["results"],
    ("decp", "/data/"): ["data"],
    ("boamp", "/records"): ["results"],
    ("francetravail", "/offres/search"): ["resultats"],
}
RAW_KEY_FIELDS: dict[tuple[str, str], list[str]] = {
    ("rechercheentreprises", "/search"): ["siren"],
    ("bodacc", "/records"): ["id"],
    ("decp", "/data/"): ["uid"],
    ("boamp", "/records"): ["idweb"],
    ("francetravail", "/offres/search"): ["id"],
}
CAPABILITY_KEY_FIELDS: dict[str, list[str]] = {
    "social.comments": ["id"],
}
KEY_FIELDS = ["url", "profile_url", "linkedin_url", "link", "PositionURI", "MatchedObjectId", "usajobsControlNumber",
              "announcementNumber", "document_number", "generated_internal_id", "internal_id", "Award ID", "award_id", "id", "job_id",
              "post_id", "place_id", "email", "domain", "name"]
VOLATILE = {"position", "rank", "fetched_at", "scraped_at", "timestamp", "provider_items", "score", "relevance",
            "image_url", "imageUrl", "thumbnail", "thumbnail_url", "image",
            "avatar_url", "author_avatar_url",
            "followers",
            "charged_through"}
MAX_RECORDS = 2_000
FAILED_OUTCOMES = {"provider_error", "provider_rate_limited", "provider_timeout"}


def _walk(obj, depth: int = 0):
    """Every list of dicts inside obj, shallowest first."""
    if depth > 3:
        return
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _walk(v, depth + 1)


def records(run: ApiRun) -> list[dict]:
    """The list of records a run produced, or [] when the result is not a list-shaped answer."""
    result = run.result if isinstance(run.result, dict) else None
    if not result:
        return []
    if run.endpoint:
        data = result.get("data")
        path = RAW_RECORD_PATHS.get((run.provider or "", run.endpoint))
        node = data
        for step in path or []:
            node = node.get(step) if isinstance(node, dict) else None
        if isinstance(node, list):
            return [r for r in node if isinstance(r, dict)][:MAX_RECORDS]
        lists = list(_walk(data))
    else:
        field = RECORD_LISTS.get(run.capability or "")
        node = result.get(field) if field else None
        if isinstance(node, list):
            return [r for r in node if isinstance(r, dict)][:MAX_RECORDS]
        lists = list(_walk(result))
    if not lists:
        return []
    return max(lists, key=len)[:MAX_RECORDS]


def record_key(rec: dict, fields: list[str] | None = None) -> tuple[str, str]:
    """(field, key) for one record: its identity field, else a hash of the record.
    `fields` are tried first (an endpoint's own identity, RAW_KEY_FIELDS)."""
    desc = rec.get("MatchedObjectDescriptor") if isinstance(rec.get("MatchedObjectDescriptor"), dict) else None
    for field in [*(fields or []), *KEY_FIELDS]:
        for source in (rec, desc or {}):
            v = source.get(field)
            if v not in (None, "", [], {}):
                return field, str(v).strip().lower()
    return "hash", fingerprint(rec)


def fingerprint(rec: dict) -> str:
    slim = {k: v for k, v in rec.items() if k not in VOLATILE}
    return hashlib.sha1(json.dumps(slim, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _index(run: ApiRun) -> tuple[str | None, dict[str, str], dict[str, dict]]:
    """(key_field, {key: fingerprint}, {key: record}) for a run's records."""
    prints: dict[str, str] = {}
    by_key: dict[str, dict] = {}
    field_seen: str | None = None
    first = (RAW_KEY_FIELDS.get((run.provider or "", run.endpoint)) if run.endpoint
             else CAPABILITY_KEY_FIELDS.get(run.capability or ""))
    for rec in records(run):
        field, key = record_key(rec, first)
        field_seen = field_seen or field
        prints[key] = fingerprint(rec)
        by_key[key] = rec
    return field_seen, prints, by_key


def _sources(run: ApiRun) -> list[dict]:
    """Every provider the run tried, in order, with its outcome and detail."""
    return [{"provider": a.provider, "outcome": a.outcome, "detail": a.detail}
            for a in sorted(run.attempts, key=lambda a: a.created_at)]


def coverage(run: ApiRun) -> dict | None:
    """Whether a terminal run's answer covers every provider it routed to.
    complete: a result was delivered, or every provider answered (an empty
    answer is then the finding). partial: a no_match while some provider never
    answered. failed: no provider answered. None for a run that reached none."""
    attempts = sorted(run.attempts, key=lambda a: a.created_at)
    if not attempts or run.status not in ("succeeded", "no_match", "failed", "timed_out"):
        return None
    failed = [{"provider": a.provider, "outcome": a.outcome, "duration_ms": a.duration_ms, "detail": a.detail}
              for a in attempts if a.outcome in FAILED_OUTCOMES]
    answered = list(dict.fromkeys(a.provider for a in attempts if a.outcome not in FAILED_OUTCOMES))
    if (CAPABILITIES.get(run.capability or "") or {}).get("billing", {}).get("bill_on_no_match") and answered:
        status = "complete"
    elif run.status == "succeeded" or (run.status == "no_match" and not failed):
        status = "complete"
    elif answered:
        status = "partial"
    else:
        status = "failed"
    return {"status": status, "providers_attempted": list(dict.fromkeys(a.provider for a in attempts)),
            "providers_succeeded": answered, "providers_failed": failed}


def reconcile(db: Session, watch: Watch) -> bool:
    """Fold the pending run into the watch once it is terminal. Returns
    whether anything was folded (False while the run is still executing)."""
    if not watch.pending_run_id:
        return False
    run = db.get(ApiRun, watch.pending_run_id)
    if run is None or run.status not in ("succeeded", "no_match", "failed", "timed_out", "cancelled", "blocked"):
        return False
    now = datetime.now(timezone.utc)
    sources = _sources(run)
    failed = [s["provider"] for s in sources if s["outcome"] in FAILED_OUTCOMES]
    if (CAPABILITIES.get(run.capability or "") or {}).get("billing", {}).get("bill_on_no_match"):
        failed = []
    if run.status == "succeeded" or (run.status == "no_match" and not failed):
        field, prints, _ = _index(run)
        old = watch.fingerprints or {}
        new = [k for k in prints if k not in old]
        changed = [k for k in prints if k in old and old[k] != prints[k]]
        removed = [k for k in old if k not in prints]
        watch.fingerprints = prints
        watch.key_field = field or watch.key_field
        watch.last_changes = {"run_id": run.id, "at": now.isoformat(), "status": run.status, "records": len(prints),
                              "new": new, "changed": changed, "removed": removed,
                              "unchanged": len(prints) - len(new) - len(changed), "sources": sources}
        watch.last_run_id = run.id
        watch.runs_count = (watch.runs_count or 0) + 1
        watch.last_run_at = now
    else:
        status, error = run.status, run.error_message
        if run.status == "no_match":
            answered = [s["provider"] for s in sources if s["outcome"] not in FAILED_OUTCOMES]
            status = "incomplete"
            error = (f"Incomplete: {', '.join(failed)} did not answer, so this no_match covers only "
                     f"{', '.join(answered) or 'no provider'}. The watch kept its last records; refresh again to retry.")
        watch.last_changes = {"run_id": run.id, "at": now.isoformat(), "status": status,
                              "error": error, "records": len(watch.fingerprints or {}),
                              "new": [], "changed": [], "removed": [], "unchanged": len(watch.fingerprints or {}),
                              "sources": sources}
        watch.last_run_id = run.id
        watch.last_run_at = now
    watch.pending_run_id = None
    db.commit()
    return True


def summary(watch: Watch) -> dict:
    lc = watch.last_changes or {}
    return {
        "watch_id": watch.id,
        "name": watch.name,
        "kind": "endpoint" if watch.endpoint else "capability",
        "capability": watch.capability,
        "provider": watch.provider,
        "endpoint": watch.endpoint,
        "input": watch.input,
        "routing": watch.routing_opts,
        "key_field": watch.key_field,
        "records": len(watch.fingerprints or {}),
        "runs": watch.runs_count or 0,
        "pending_run_id": watch.pending_run_id,
        "last_run_id": watch.last_run_id,
        "last_run_at": watch.last_run_at.isoformat() if watch.last_run_at else None,
        "last_changes": ({"status": lc.get("status"), "at": lc.get("at"), "run_id": lc.get("run_id"),
                          "new": len(lc.get("new") or []), "changed": len(lc.get("changed") or []),
                          "removed": len(lc.get("removed") or []), "unchanged": lc.get("unchanged", 0),
                          "error": lc.get("error"), "sources": lc.get("sources") or []} if lc else None),
        "created_at": watch.created_at.isoformat() if watch.created_at else None,
    }


def changes(db: Session, watch: Watch) -> dict | None:
    """The last run's new and changed records in full, the removed keys, and
    the counts. None until a run has been folded in."""
    lc = watch.last_changes
    if not lc:
        return None
    out = {"run_id": lc.get("run_id"), "at": lc.get("at"), "status": lc.get("status"), "key_field": watch.key_field,
           "counts": {"records": lc.get("records", 0), "new": len(lc.get("new") or []),
                      "changed": len(lc.get("changed") or []), "removed": len(lc.get("removed") or []),
                      "unchanged": lc.get("unchanged", 0)},
           "new": [], "changed": [], "removed": list(lc.get("removed") or []), "error": lc.get("error"),
           "sources": lc.get("sources") or []}
    run = db.get(ApiRun, lc.get("run_id")) if lc.get("run_id") else None
    if run is not None and run.status in ("succeeded", "no_match"):
        _, _, by_key = _index(run)
        out["new"] = [by_key[k] for k in lc.get("new") or [] if k in by_key]
        out["changed"] = [by_key[k] for k in lc.get("changed") or [] if k in by_key]
    return out
