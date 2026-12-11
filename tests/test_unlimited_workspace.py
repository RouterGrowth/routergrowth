
import importlib
import json
from datetime import datetime, timedelta, timezone

import pytest

LAPSED = lambda: (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()


def _db():
    return importlib.import_module("app.db").SessionLocal()


def _name(monkeypatch, *orgs):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "unlimited_org_ids", " , ".join(orgs))


def _empty(org):
    from app import billing
    with _db() as db:
        wallet = billing.get_or_create_wallet(db, org)
        if wallet.balance_micro:
            billing.debit(db, wallet.id, wallet.balance_micro, "manual_adjustment", note="test")


def _books(org):
    from app import billing
    from app.models import WalletLedgerEntry
    with _db() as db:
        wallet = billing.get_or_create_wallet(db, org)
        return (int(wallet.balance_micro), int(wallet.reserved_micro),
                db.query(WalletLedgerEntry).filter_by(wallet_id=wallet.id).count())


def _run(s, input=None, **kw):
    body = {"capability": "contact.find",
            "input": input or {"first_name": "Alex", "last_name": "Rivera", "company_domain": "example.com"},
            "routing": {"provider": "leadmagic"}, **kw}
    return s["client"].post("/v1/run", json=body, headers=s["headers"])


@pytest.fixture()
def team(signed_up, monkeypatch):
    _name(monkeypatch, signed_up["org"])
    _empty(signed_up["org"])
    return signed_up





def test_a_miss_and_a_provider_failure_close_their_holds_without_a_ledger_line(team):
    from app.models import ApiRun, WalletReservation
    before = _books(team["org"])
    missed = _run(team, input={"first_name": "No", "last_name": "Match", "company_domain": "nomatch.example.com"}).json()
    failed = _run(team, input={"first_name": "Will", "last_name": "Fail", "company_domain": "fail.example.com"}).json()
    assert missed["status"] == "no_match" and failed["status"] == "failed"
    assert missed["billing"]["charged"] == failed["billing"]["charged"] == "0"
    assert _books(team["org"]) == before
    with _db() as db:
        for run_id in (missed["run_id"], failed["run_id"]):
            assert db.get(ApiRun, run_id).charged_micro == 0
            assert all(h.closed_at is not None and h.settled_micro == 0
                       for h in db.query(WalletReservation).filter_by(run_id=run_id))


def test_a_queued_run_passes_the_gate_that_refuses_an_empty_wallet(team):
    before = _books(team["org"])
    r = _run(team, **{"async": True})
    assert r.status_code in (200, 202), r.text
    d = team["client"].get(f"/v1/runs/{r.json()['run_id']}?wait=10", headers=team["headers"]).json()
    assert d["done"] is True and d["status"] == "succeeded"
    assert _books(team["org"]) == before


def test_a_batch_runs_on_an_empty_wallet(team):
    from app.models import ApiRun
    before = _books(team["org"])
    inputs = [{"first_name": "Alex", "last_name": n, "company_domain": "example.com"} for n in ("Rivera", "Stone")]
    r = team["client"].post("/mcp", headers=team["headers"], json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "batch_run", "arguments": {"capability": "contact.find", "inputs": inputs, "max_total_cost": "5.00",
                                                      "idempotency_key": "b1", "wait_seconds": 10}}})
    result = r.json()["result"]
    body = json.loads(result["content"][0]["text"])
    assert not result.get("isError"), body
    with _db() as db:
        assert [db.get(ApiRun, i).status for i in body["run_ids"]] == ["succeeded", "succeeded"]
    assert _books(team["org"]) == before














def test_losing_the_plan_changes_neither_prices_nor_tables(team):
    from app import pricing, tables
    with _db() as db:
        assert pricing.workspace_markup_bps(db, team["org"]) == pricing.SHOWN_MARKUP_BPS
        assert tables.quota(db, team["org"])["max_rows"] == tables.QUOTAS["scale"][0]



def test_a_warmup_renews_on_an_empty_wallet_without_a_debit(team):
    from app.executor import ResourceStore
    from app.ops import warmups as ops
    before = _books(team["org"])
    with _db() as db:
        store = ResourceStore(db, team["org"], "mailivery")
        store.put("warmup", "a@getacme.com", "126", {"status": "active", "emails_per_day": 20, "paid_per_day": 20,
                                                     "charged_through": LAPSED(), "unpaid_since": LAPSED()})
        done = ops.renew(db, apply=True, pause_unpaid=True)
        assert [r["result"] for r in done] == ["not charged, unlimited workspace"]
        meta = store.get("warmup", "a@getacme.com")["meta"]
        assert datetime.fromisoformat(meta["charged_through"]) > datetime.now(timezone.utc) + timedelta(days=29)
        assert "unpaid_since" not in meta and meta["status"] == "active"
        assert ops.renew(db, apply=True) == []
    assert _books(team["org"]) == before


def test_a_connected_account_renews_on_an_empty_wallet_without_a_debit(team):
    from app.executor import ResourceStore
    from app.ops import linkedin as ops
    before = _books(team["org"])
    with _db() as db:
        store = ResourceStore(db, team["org"], "unipile")
        store.put("linkedin_account", "second", "acc_1", {"status": "OK", "charged_through": LAPSED(), "unpaid_since": LAPSED()})
        done = ops.renew(db, apply=True, disconnect_unpaid=True)
        assert [r["result"] for r in done] == ["not charged, unlimited workspace"]
        meta = store.get("linkedin_account", "second")["meta"]
        assert datetime.fromisoformat(meta["charged_through"]) > datetime.now(timezone.utc) + timedelta(days=29)
        assert "unpaid_since" not in meta
    assert _books(team["org"]) == before


def test_an_inbox_renews_without_a_debit_even_outside_the_team_list(team):
    from app.executor import ResourceStore
    from app.ops import agentmail as ops
    before = _books(team["org"])
    with _db() as db:
        store = ResourceStore(db, team["org"], "agentmail")
        store.put("inbox", "g@try.com", "g@try.com", {"domain": "try.com", "charged_through": LAPSED()})
        done = ops.renew(db, apply=True, release_unpaid=True)
        assert [r["result"] for r in done] == ["not charged, unlimited workspace"]
        assert datetime.fromisoformat(store.get("inbox", "g@try.com")["meta"]["charged_through"]) > datetime.now(timezone.utc)
    assert _books(team["org"]) == before


def test_a_named_workspace_with_money_still_is_not_debited_for_a_seat(team):
    from app import billing
    from app.executor import ResourceStore
    from app.ops import warmups as ops
    with _db() as db:
        billing.credit(db, billing.get_or_create_wallet(db, team["org"]).id, 49_610_000, "topup", note="test")
    before = _books(team["org"])
    with _db() as db:
        ResourceStore(db, team["org"], "mailivery").put(
            "warmup", "a@getacme.com", "126", {"status": "active", "emails_per_day": 20, "charged_through": LAPSED()})
        ops.renew(db, apply=True)
    assert _books(team["org"]) == before



def _armed_topup(org, monkeypatch):
    from app import stripe_gateway
    touched = []

    class Stripe:
        def __getattr__(self, name):
            touched.append(name)
            raise RuntimeError("stripe was called")
    monkeypatch.setattr(stripe_gateway, "is_configured", lambda: True)
    monkeypatch.setattr(stripe_gateway, "_stripe", lambda: Stripe())
    monkeypatch.setattr(stripe_gateway, "get_or_create_customer", lambda db, o: "cus_1")
    with _db() as db:
        setting = stripe_gateway.get_auto_topup(db, org)
        setting.enabled, setting.threshold_micro, setting.amount_micro = True, 1_000_000_000, 50_000_000
        db.commit()
    return touched


def test_auto_top_up_cannot_fire_for_it_and_still_fires_for_a_customer(signed_up, monkeypatch):
    from app import stripe_gateway
    from app.models import AutoTopupSetting
    touched = _armed_topup(signed_up["org"], monkeypatch)
    _name(monkeypatch, signed_up["org"])
    with _db() as db:
        stripe_gateway.maybe_auto_topup(db, signed_up["org"])
        assert touched == []
        assert db.query(AutoTopupSetting).filter_by(organization_id=signed_up["org"]).one().last_attempt_at is None

    _name(monkeypatch, "org_someone_else")
    with _db() as db:
        stripe_gateway.maybe_auto_topup(db, signed_up["org"])
    assert touched == ["Invoice"]


def test_a_run_never_reaches_stripe(team, monkeypatch):
    touched = _armed_topup(team["org"], monkeypatch)
    assert _run(team).json()["status"] == "succeeded"
    assert touched == []




def test_an_old_pay_link_lands_on_the_wallet_page_with_no_checkout(team, monkeypatch):
    from app import pay_links, stripe_gateway
    touched = _armed_topup(team["org"], monkeypatch)
    r = team["client"].get(f"/v1/pay/{pay_links.token(team['org'], 'topup', '50')}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("/dashboard#/billing")
    assert touched == []
    assert stripe_gateway.is_configured()


def test_the_wallet_says_so_and_offers_no_pay_links(team):
    from app import pay_links
    w = team["client"].get("/v1/wallet", headers=team["headers"]).json()
    assert w["unlimited"] is True and w["balance"] == "0"
    with _db() as db:
        assert pay_links.offer(db, team["org"], 1_000_000) == {}







def test_a_customer_keeps_its_plan_rate_and_tables_quota(signed_up, monkeypatch):
    from app import pricing, tables
    _name(monkeypatch, "org_the_team")
    with _db() as db:
        assert pricing.workspace_markup_bps(db, signed_up["org"]) == pricing.PAYG_MARKUP_BPS
        assert tables.quota(db, signed_up["org"])["max_rows"] == tables.QUOTAS[None][0]


def test_the_list_is_empty_by_default_and_ignores_blanks(client, monkeypatch):
    from app import billing
    from app.config import get_settings
    assert get_settings().unlimited_org_ids == ""
    assert billing.unlimited("") is False and billing.unlimited("org_x") is False
    _name(monkeypatch, "org_a", "", "org_b")
    assert billing.unlimited("org_a") and billing.unlimited("org_b")
    assert not billing.unlimited("") and not billing.unlimited("org_c") and not billing.unlimited(None)




def test_no_path_can_grant_it(client):
    from pathlib import Path

    from app.models import Organization, WalletAccount
    assert not any("unlimited" in c.name for c in Organization.__table__.columns)
    assert not any("unlimited" in c.name for c in WalletAccount.__table__.columns)
    app_dir = Path(importlib.import_module("app").__file__).parent
    readers = {p.relative_to(app_dir).as_posix() for p in app_dir.rglob("*.py") if "unlimited_org_ids" in p.read_text()}
    assert readers == {"config.py", "billing.py"}





def test_a_hold_taken_before_it_was_named_closes_as_real_money(signed_up, monkeypatch):
    from app import billing
    from app.models import WalletLedgerEntry
    with _db() as db:
        wallet = billing.get_or_create_wallet(db, signed_up["org"])
        res = billing.reserve(db, wallet.id, "run_1", 100_000)
        res_id = res.id
    _name(monkeypatch, signed_up["org"])
    with _db() as db:
        billing.settle(db, res_id, 40_000)
        wallet = billing.get_or_create_wallet(db, signed_up["org"])
        assert int(wallet.balance_micro) == 960_000 and int(wallet.reserved_micro) == 0
        assert db.query(WalletLedgerEntry).filter_by(wallet_id=wallet.id, type="usage_charge").count() == 1


def test_an_unfunded_hold_closes_once_and_never_moves_money_after_removal(signed_up, monkeypatch):
    from app import billing
    from app.errors import ApiError
    _name(monkeypatch, signed_up["org"])
    before = _books(signed_up["org"])
    with _db() as db:
        wallet = billing.get_or_create_wallet(db, signed_up["org"])
        first = billing.reserve(db, wallet.id, "run_1", 100_000).id
        second = billing.reserve(db, wallet.id, "run_2", 100_000).id
    _name(monkeypatch)
    with _db() as db:
        billing.settle(db, first, 40_000)
        billing.release(db, second)
        for close in (lambda: billing.settle(db, first, 1), lambda: billing.release(db, second)):
            with pytest.raises(ApiError):
                close()
        third = billing.reserve(db, billing.get_or_create_wallet(db, signed_up["org"]).id, "run_3", 100_000)
        assert third.status == "held"
        billing.release(db, third.id)
    balance, reserved, _ = _books(signed_up["org"])
    assert (balance, reserved) == before[:2]


def test_settling_above_the_hold_is_still_refused(team):
    from app import billing
    from app.errors import ApiError
    with _db() as db:
        res = billing.reserve(db, billing.get_or_create_wallet(db, team["org"]).id, "run_1", 100_000)
        with pytest.raises(ApiError):
            billing.settle(db, res.id, 100_001)



