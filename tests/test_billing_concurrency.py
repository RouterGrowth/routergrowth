
import sys

import pytest


@pytest.fixture()
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/wallet.db")
    for mod in list(sys.modules):
        if mod.startswith("app"):
            del sys.modules[mod]
    from app import billing, models
    from app.db import Base, SessionLocal, engine
    Base.metadata.create_all(engine)
    db = SessionLocal()
    org = models.Organization(name="Acme")
    db.add(org)
    db.commit()
    wallet = billing.get_or_create_wallet(db, org.id)
    billing.credit(db, wallet.id, 5_000_000, "promotional_credit", note="signup credit")
    db.close()
    yield billing, models, SessionLocal, wallet.id
    engine.dispose()


def _fresh_row(SessionLocal, models, wallet_id):
    db = SessionLocal()
    try:
        return db.get(models.WalletAccount, wallet_id)
    finally:
        db.close()


def test_stale_session_settlement_keeps_the_other_sessions_charge(fresh):
    billing, models, SessionLocal, wallet_id = fresh
    a, b = SessionLocal(), SessionLocal()
    a.get(models.WalletAccount, wallet_id)
    ra = billing.reserve(a, wallet_id, "run_a", 300_000)
    rb = billing.reserve(b, wallet_id, "run_b", 300_000)
    billing.settle(b, rb.id, 200_000)
    billing.settle(a, ra.id, 250_000)
    row = _fresh_row(SessionLocal, models, wallet_id)
    assert row.balance_micro == 5_000_000 - 200_000 - 250_000
    assert row.reserved_micro == 0
    ledger_sum = sum(e.amount_micro for e in SessionLocal().query(models.WalletLedgerEntry)
                     .filter(models.WalletLedgerEntry.wallet_id == wallet_id,
                             models.WalletLedgerEntry.type.notin_(("reservation", "reservation_release"))))
    assert ledger_sum == row.balance_micro


def test_stale_session_release_keeps_the_reserve_in_step(fresh):
    billing, models, SessionLocal, wallet_id = fresh
    a, b = SessionLocal(), SessionLocal()
    a.get(models.WalletAccount, wallet_id)
    ra = billing.reserve(a, wallet_id, "run_a", 100_000)
    rb = billing.reserve(b, wallet_id, "run_b", 400_000)
    billing.settle(b, rb.id, 400_000)
    billing.release(a, ra.id)
    row = _fresh_row(SessionLocal, models, wallet_id)
    assert (row.balance_micro, row.reserved_micro) == (4_600_000, 0)


