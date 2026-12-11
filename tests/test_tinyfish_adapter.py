
import importlib

import httpx
import pytest

from app.adapters.base import RawProviderResponse
from app.adapters.tinyfish import (DEFAULT_MAX_STEPS, PRICING, STEP_PRICE_MICRO, STEP_USD, VERIFIED,
                                   TinyFishAdapter, _body, steps_taken)
from app.errors import ApiError

RUN = {"url": "https://example.com/pricing", "goal": " List every plan with its price. "}


def _resp(status, body):
    return RawProviderResponse(status_code=status, payload=body, duration_ms=10)


def _run(status, steps, **extra):
    return _resp(200, {"run_id": "r1", "_run_id": "r1", "status": status, "num_of_steps": steps,
                       "steps": [{"action": f"step {i}"} for i in range(steps or 0)], **extra})


def test_body_never_reaches_the_platform_vault_or_profiles():
    body = _body({**RUN, "max_steps": 8, "output_schema": {"type": "object"},
                  "use_vault": True, "use_profile": True, "proxy_config": {"enabled": True}})
    assert body == {"url": "https://example.com/pricing", "goal": "List every plan with its price.",
                    "api_integration": "routergrowth",
                    "agent_config": {"max_steps": 8, "max_duration_seconds": 600},
                    "output_schema": {"type": "object"}}
    assert _body(RUN)["agent_config"]["max_steps"] == DEFAULT_MAX_STEPS


def test_validation():
    a = TinyFishAdapter(0)
    assert a.validate_input("web.agent", dict(RUN))
    for bad in ({"goal": "g"}, {"url": "example.com", "goal": "g"}, {"url": "https://example.com", "goal": "  "},
                {**RUN, "max_steps": 0}, {**RUN, "max_steps": 101}, {**RUN, "max_steps": True},
                {**RUN, "output_schema": "a string"}):
        with pytest.raises(ApiError) as e:
            a.validate_input("web.agent", bad)
        assert e.value.code == "invalid_request"
    with pytest.raises(ApiError) as e:
        a.validate_input("web.scrape", {"url": "https://example.com"})
    assert e.value.code == "provider_not_available"




def test_classification():
    a = TinyFishAdapter(0)
    assert a.classify("web.agent", _run("COMPLETED", 6, result={"plans": []})).kind == "succeeded"
    blocked = _run("FAILED", 9, error={"code": "site_blocked", "message": "Login wall", "category": "AGENT_FAILURE"})
    o = a.classify("web.agent", blocked)
    assert o.kind == "succeeded" and o.billable
    out = a.normalize("web.agent", blocked)
    assert out["status"] == "goal_not_reached" and out["steps"] == 9 and out["error"]["code"] == "site_blocked"
    assert len(out["actions"]) == 9 and "billed" in out["note"]
    never = _run("FAILED", 0, error={"message": "Could not open the page", "category": "AGENT_FAILURE"})
    assert (a.classify("web.agent", never).kind, a.classify("web.agent", never).billable) == ("no_match", False)
    for failed in (_run("FAILED", 4, error={"message": "busy", "category": "SYSTEM_FAILURE"}),
                   _run("FAILED", 4, error={"message": "?", "category": "UNKNOWN"}), _run("CANCELLED", 4)):
        o = a.classify("web.agent", failed)
        assert o.kind == "provider_error" and not o.billable
    assert a.classify("web.agent", _resp(408, {"_timed_out": True, "num_of_steps": 30})).kind == "provider_timeout"
    assert a.classify("web.agent", _resp(429, {})).kind == "provider_rate_limited"
    assert "credentials" in a.classify("web.agent", _resp(401, {})).detail
    assert "wallet" in a.classify("web.agent", _resp(402, {})).detail
    assert a.classify("web.agent", _resp(400, {"error": {"code": "INVALID_INPUT", "message": "bad url"}})).detail.endswith("bad url")




def test_normalize_a_completed_run():
    out = TinyFishAdapter(0).normalize("web.agent", _run("COMPLETED", 2, result={"plans": ["Plus"]},
                                                         started_at="2026-10-08T10:00:00Z", finished_at="2026-10-08T10:00:40Z"))
    assert out == {"run_id": "r1", "status": "completed", "result": {"plans": ["Plus"]}, "steps": 2,
                   "actions": ["step 0", "step 1"], "started_at": "2026-10-08T10:00:00Z",
                   "finished_at": "2026-10-08T10:00:40Z"}


def test_execute_polls_to_the_end_and_cancels_what_it_stops_watching(monkeypatch):
    tf = importlib.import_module("app.adapters.tinyfish")
    monkeypatch.setattr(tf.time, "sleep", lambda s: None)
    calls = []

    def post(url, **kw):
        calls.append(("POST", url))
        return httpx.Response(200, json={"run_id": "r1", "error": None})

    polls = iter([httpx.Response(200, json={"status": "RUNNING"}), httpx.Response(503, json={}),
                  httpx.Response(200, json={"status": "COMPLETED", "num_of_steps": 3, "result": {"ok": True}})])

    def get(url, **kw):
        calls.append(("GET", url))
        assert kw["params"] == {"screenshots": "none", "html": "none"}
        return next(polls)

    monkeypatch.setattr(tf.httpx, "post", post)
    monkeypatch.setattr(tf.httpx, "get", get)
    r = tf.TinyFishAdapter(0).execute("web.agent", dict(RUN), None)
    assert r.status_code == 200 and r.payload["_run_id"] == "r1" and r.payload["num_of_steps"] == 3
    assert [c[0] for c in calls] == ["POST", "GET", "GET", "GET"]

    calls.clear()
    monkeypatch.setattr(tf, "MAX_WAIT_S", 0)
    monkeypatch.setattr(tf.httpx, "get", lambda url, **kw: httpx.Response(200, json={"status": "CANCELLED", "num_of_steps": 7}))
    r = tf.TinyFishAdapter(0).execute("web.agent", dict(RUN), None)
    assert r.status_code == 408 and r.payload["_timed_out"] and r.payload["num_of_steps"] == 7
    assert calls[-1] == ("POST", "https://agent.tinyfish.ai/v1/runs/r1/cancel")

    monkeypatch.setattr(tf.httpx, "post", lambda url, **kw: httpx.Response(402, json={"error": {"code": "INSUFFICIENT_CREDITS", "message": "top up"}}))
    assert tf.TinyFishAdapter(0).execute("web.agent", dict(RUN), None).status_code == 402


