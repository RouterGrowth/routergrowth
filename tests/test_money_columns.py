
import pytest


def _session():
    from app.db import SessionLocal
    return SessionLocal()


def test_every_money_column_is_bigint_on_postgres():
    from sqlalchemy.dialects import postgresql

    from app.db import Base
    from app import models
    money = {f"{t.name}.{c.name}": c.type.compile(dialect=postgresql.dialect())
             for t in Base.metadata.tables.values() for c in t.columns if c.name.endswith(("_micro", "_cents"))}
    assert "wallet_accounts.balance_micro" in money and "wallet_ledger_entries.amount_micro" in money
    assert {name: sql for name, sql in money.items() if sql != "BIGINT"} == {}


def test_sums_of_money_read_back_as_int():
    from decimal import Decimal

    from sqlalchemy import func
    from sqlalchemy.dialects import postgresql

    from app.models import Money, WalletLedgerEntry
    total = func.coalesce(func.sum(WalletLedgerEntry.amount_micro), 0)
    assert isinstance(total.type, Money)
    read = total.type.result_processor(postgresql.dialect(), None)(Decimal("3000000000"))
    assert read == 3_000_000_000 and type(read) is int


