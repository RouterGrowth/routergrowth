
import importlib

import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")


def _run(s, capability="seo.serp", inp=None, **extra):
    body = {"capability": capability, "input": inp or {"keyword": "best crm"}, **extra}
    return s["client"].post("/v1/run", json=body, headers=s["headers"])


def test_fast_run_answers_inline_with_async_fields(signed_up):
    r = _run(signed_up)
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "succeeded" and d["done"] is True and d["stoppable"] is False
    assert d["poll_url"] == f"/v1/runs/{d['run_id']}" and d["result"]["simulated"] is True




def test_pre_execution_errors_still_surface_as_errors(signed_up):
    r = _run(signed_up, capability="does.not.exist", inp={})
    assert r.status_code == 404 and r.json()["error"]["code"] == "capability_not_found"
    r = _run(signed_up, inp={"keyword": "fail crm"}, routing={"provider": "dataforseo"})
    assert r.status_code == 200 and r.json()["status"] == "failed"


def test_cancel_only_queued_runs(signed_up, monkeypatch):
    c, h = signed_up["client"], signed_up["headers"]
    worker = importlib.import_module("app.worker")
    monkeypatch.setattr(worker, "submit", lambda run_id: None)
    r = _run(signed_up, **{"async": True})
    assert r.status_code == 202 and r.json()["status"] == "queued" and r.json()["stoppable"] is True
    run_id = r.json()["run_id"]
    d = c.post(f"/v1/runs/{run_id}/cancel", headers=h).json()
    assert d["status"] == "cancelled" and d["done"] is True and d["billing"]["charged"] in (None, "0")
    assert c.post(f"/v1/runs/{run_id}/cancel", headers=h).json()["error"]["code"] == "invalid_request"
    assert c.get("/v1/wallet", headers=h).json()["balance"] == "1"
    worker._job(run_id)
    assert c.get(f"/v1/runs/{run_id}", headers=h).json()["status"] == "cancelled"




def test_worker_recovery_marks_interrupted_runs(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    models = importlib.import_module("app.models")
    worker = importlib.import_module("app.worker")
    db = importlib.import_module("app.db").SessionLocal()
    try:
        r = _run(signed_up).json()
        run = db.get(models.ApiRun, r["run_id"])
        run.status = "running"
        db.commit()
    finally:
        db.close()
    out = worker.recover_on_startup(min_age_s=0)
    assert out["failed"] == 1
    d = c.get(f"/v1/runs/{r['run_id']}", headers=h).json()
    assert d["status"] == "failed" and d["error"]["code"] == "interrupted"


