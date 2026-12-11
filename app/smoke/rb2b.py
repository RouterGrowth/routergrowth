"""python -m app.smoke.rb2b [ip_address]  (needs RB2B_API_KEY; at most 4 credits)
   python -m app.smoke.rb2b --misses N  (N sure misses, then watches the balance)"""
import json
import sys
import time
import uuid
from datetime import datetime, timezone

from ..adapters.base import parse_json
from ..adapters.endpoint import EndpointAdapter, send
from ..catalog.endpoint_manifests import MANIFESTS
from ..config import get_settings
from ..db import SessionLocal
from ..errors import ApiError
from ..models import ApiRun, ProviderEndpoint

MISS_IP = "192.0.2.1"
WAIT_S = 120
POLL_S = 15


def _credits() -> float | None:
    r = send("GET", "https://api.rb2b.com/api/v1/credits", headers={"Api-Key": get_settings().rb2b_api_key}, timeout=15)
    body = parse_json(r)
    return float(body["credits_remaining"]) if r.status_code < 400 and body.get("credits_remaining") is not None else None


def _call(rows: dict, endpoint: str, body: dict):
    e = rows[endpoint]
    row = ProviderEndpoint(provider="rb2b", endpoint=endpoint, method=e["method"], title=e["title"],
                           description=e["description"], tags=e["tags"], input=e["input"], example=e["example"], cost=e["cost"])
    adapter = EndpointAdapter(row, hold_micro=0)
    print(f"RUN   {e['method']} {endpoint} {json.dumps(body)} ...", flush=True)
    try:
        payload = adapter.validate_input({"body": body, "query": {}, "path": {}})
    except ApiError as exc:
        print(f"      -> refused before the call: {exc.message}")
        return "refused", {}
    resp = adapter.execute(payload)
    outcome = adapter.classify(resp)
    print(f"      -> {outcome.kind} HTTP {resp.status_code} in {resp.duration_ms} ms")
    print(f"      {json.dumps(resp.payload, default=str)[:700]}")
    return outcome.kind, resp.payload if isinstance(resp.payload, dict) else {}


def _settle(before: float | None, billed: int) -> None:
    """Report what the calls spent, waiting out RB2B's delayed balance."""
    if before is None:
        print("credits: balance unreadable, nothing to compare")
        return
    after = _credits()
    deadline = time.monotonic() + (WAIT_S if billed else 0)
    while billed and after == before and time.monotonic() < deadline:
        print(f"      balance still {after}, RB2B updates it with a delay; checking again in {POLL_S} s", flush=True)
        time.sleep(POLL_S)
        after = _credits()
    if after is None:
        print("credits after: unreadable")
    elif billed and after == before:
        print(f"credits after: {after} (unchanged after {WAIT_S} s; rerun later to see the {billed} billed call(s) land)")
    else:
        print(f"credits after: {after} (spent {before - after:g}; {billed} call(s) returned data, misses are free)")


def misses(n: int, watch_s: int = 600) -> int:
    """Settle whether a 404 costs a credit: n lookups of addresses that cannot
    exist, then the balance every POLL_S for watch_s. Other RB2B runs on the
    platform key in the same window are listed, since they move it too."""
    rows = {e["endpoint"]: e for e in MANIFESTS["rb2b"]}
    start = datetime.now(timezone.utc)
    before = _credits()
    print(f"credits before: {before}", flush=True)
    kinds = [_call(rows, "/hem_to_best_linkedin", {"email": f"rg-miss-{uuid.uuid4().hex[:10]}@example.invalid"})[0]
             for _ in range(n)]
    for waited in range(POLL_S, watch_s + 1, POLL_S):
        time.sleep(POLL_S)
        print(f"+{waited}s credits: {_credits()}", flush=True)
    db = SessionLocal()
    try:
        others = (db.query(ApiRun).filter(ApiRun.provider == "rb2b", ApiRun.created_at >= start)
                  .order_by(ApiRun.created_at).all())
    finally:
        db.close()
    print(f"\n{kinds.count('no_match')} of {n} probes missed; {len(others)} other RB2B run(s) in the window:")
    for r in others:
        print(f"  {r.created_at:%H:%M:%S} {r.endpoint} {r.status}")
    return 0 if kinds.count("no_match") == n else 1


def main(argv: list[str]) -> int:
    s = get_settings()
    if not s.enable_live_providers:
        print("ENABLE_LIVE_PROVIDERS is off; aborting.")
        return 2
    if not s.rb2b_api_key:
        print("RB2B_API_KEY is not set.")
        return 2
    if argv[:1] == ["--misses"]:
        return misses(int(argv[1]) if len(argv) > 1 else 10)
    ip = argv[0] if argv else MISS_IP
    rows = {e["endpoint"]: e for e in MANIFESTS["rb2b"]}
    before = _credits()
    print(f"credits before: {before}")
    kinds = []
    kind, _ = _call(rows, "/ip_to_company", {"ip_address": ip})
    kinds.append(kind)
    kind, data = _call(rows, "/ip_to_hem", {"ip_address": ip})
    kinds.append(kind)
    results = data.get("results") or []
    best = max(results, key=lambda r: float(r.get("score") or r.get("percentage") or 0), default=None)
    if best and best.get("md5"):
        kind, _ = _call(rows, "/hem_to_business_profile", {"md5": best["md5"]})
        kinds.append(kind)
    elif kind in ("succeeded", "no_match") and ip != MISS_IP:
        print("      no hashed email on this IP; hem_to_business_profile skipped")
    failures = sum(1 for k in kinds if k not in ("succeeded", "no_match"))
    _settle(before, sum(1 for k in kinds if k == "succeeded"))
    print("\nRB2B answered every call." if not failures else f"\n{failures} call(s) failed or were refused.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
