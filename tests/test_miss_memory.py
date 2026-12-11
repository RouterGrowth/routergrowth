import importlib

import pytest

pytestmark = pytest.mark.usefixtures("reference_rate")

MISS = {"first_name": "No", "last_name": "Match", "company_domain": "nomatch.example.com"}


def run(s, input=None, routing=None, capability="contact.find"):
    body = {"capability": capability, "input": input or MISS, "routing": {"provider": "leadmagic", **(routing or {})}}
    return s["client"].post("/v1/run", json=body, headers=s["headers"])


def _db():
    return importlib.import_module("app.db").SessionLocal(), importlib.import_module("app.models")


def every_provider():
    from app.routing import rank
    return len(rank("contact.find", "best_value", None))


def attempts(run_id):
    db, m = _db()
    with db:
        return db.query(m.ProviderAttempt).filter(m.ProviderAttempt.run_id == run_id).count()


def test_repeated_miss_is_replayed_without_a_provider_call(signed_up):
    first, second = run(signed_up).json(), run(signed_up).json()
    assert first["status"] == second["status"] == "no_match"
    assert attempts(first["run_id"]) == every_provider()
    assert attempts(second["run_id"]) == 0
    assert second["billing"]["charged"] == "0"
    assert first["run_id"] in second["error"]["message"] and "routing.fresh" in second["error"]["message"]
    w = signed_up["client"].get("/v1/wallet", headers=signed_up["headers"]).json()
    assert w["balance"] == "1" and w["reserved"] == "0"


def test_a_replay_is_not_evidence_for_the_next_one(signed_up):
    first = run(signed_up).json()
    run(signed_up)
    db, m = _db()
    with db:
        db.query(m.ProviderAttempt).filter(m.ProviderAttempt.run_id == first["run_id"]).delete()
        db.query(m.WalletReservation).filter(m.WalletReservation.run_id == first["run_id"]).delete()
        db.query(m.ApiRun).filter(m.ApiRun.id == first["run_id"]).delete()
        db.commit()
    third = run(signed_up).json()
    assert attempts(third["run_id"]) == every_provider()


def test_fresh_other_input_and_other_routing_all_run(signed_up):
    run(signed_up)
    assert attempts(run(signed_up, routing={"fresh": True}).json()["run_id"]) == every_provider()
    other = {**MISS, "first_name": "Nope"}
    assert attempts(run(signed_up, input=other).json()["run_id"]) == every_provider()
    assert attempts(run(signed_up, routing={"max_cost": "0.5"}).json()["run_id"]) == every_provider()




def test_capabilities_that_move_are_never_replayed(signed_up):
    q = {"query": "routergrowth", "limit": 3}
    a = signed_up["client"].post("/v1/run", json={"capability": "web.search", "input": q}, headers=signed_up["headers"]).json()
    b = signed_up["client"].post("/v1/run", json={"capability": "web.search", "input": q}, headers=signed_up["headers"]).json()
    assert a["status"] == b["status"] == "succeeded" and "repeat_of" not in b
    assert attempts(b["run_id"]) == 1
