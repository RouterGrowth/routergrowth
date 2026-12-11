from datetime import datetime, timedelta, timezone


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def _wallet(org_id):
    from app import billing
    db = _db()
    try:
        w = billing.get_or_create_wallet(db, org_id)
        return w.id, w.balance_micro, w.reserved_micro
    finally:
        db.close()


def _expire(days: float) -> list[dict]:
    from app import verification
    db = _db()
    try:
        return verification.expire_signup_credits(db, now=datetime.now(timezone.utc) + timedelta(days=days))
    finally:
        db.close()


def _move(org_id: str, amount_micro: int, type_: str):
    from app import billing
    db = _db()
    try:
        wallet = billing.get_or_create_wallet(db, org_id)
        (billing.credit if amount_micro > 0 else billing.debit)(db, wallet.id, abs(amount_micro), type_)
    finally:
        db.close()


def test_the_signup_grant_is_tagged_and_the_wallet_says_when_it_ends(signed_up):
    w = signed_up["client"].get("/v1/wallet", headers=signed_up["headers"]).json()
    assert w["signup_credit"]["left"] == "1"
    ends = datetime.fromisoformat(w["signup_credit"]["expires_at"])
    assert timedelta(days=6, hours=23) < ends - datetime.now(timezone.utc) <= timedelta(days=7)


def test_unspent_credit_expires_after_seven_days_once(signed_up):
    assert _expire(6.9) == []
    rows = _expire(7.01)
    assert [r["expired_micro"] for r in rows] == [1_000_000]
    assert _wallet(signed_up["org"])[1] == 0
    assert _expire(8) == []
    w = signed_up["client"].get("/v1/wallet", headers=signed_up["headers"]).json()
    assert "signup_credit" not in w
    tx = signed_up["client"].get("/v1/wallet/transactions", headers=signed_up["headers"]).json()["items"]
    assert any(t["type"] == "promotional_credit_expiry" and t["amount"] == "-1" for t in tx)


def test_calls_come_out_of_the_credit_first_and_deposits_never_expire(signed_up):
    _move(signed_up["org"], -300_000, "usage_charge")
    _move(signed_up["org"], 10_000_000, "topup")
    assert [r["expired_micro"] for r in _expire(7.01)] == [700_000]
    assert _wallet(signed_up["org"])[1] == 10_000_000

    from app import billing
    db = _db()
    try:
        org2 = signed_up["client"].post("/v1/dev/signup", json={"email": "two@example.com", "organization_name": "Two"}).json()
        w2 = billing.get_or_create_wallet(db, org2["organization_id"]).id
        billing.credit(db, w2, 5_000_000, "topup")
        billing.debit(db, w2, 2_000_000, "usage_charge")
    finally:
        db.close()
    rows = {r["wallet_id"]: r["expired_micro"] for r in _expire(7.02)}
    assert rows == {w2: 0}
    assert _wallet(org2["organization_id"])[1] == 4_000_000


def test_a_held_call_still_settles_and_old_credit_never_expires(signed_up):
    from app import billing
    from app.models import WalletLedgerEntry
    db = _db()
    try:
        wallet = billing.get_or_create_wallet(db, signed_up["org"])
        billing.reserve(db, wallet.id, "run_x", 400_000)
        grant = db.query(WalletLedgerEntry).filter_by(wallet_id=wallet.id, type="promotional_credit").one()
        grant_ref = grant.reference
    finally:
        db.close()
    assert grant_ref == "signup_credit_expiring"
    assert [r["expired_micro"] for r in _expire(7.01)] == [600_000]
    wid, balance, reserved = _wallet(signed_up["org"])
    assert (balance, reserved) == (400_000, 400_000)

    db = _db()
    try:
        org3 = signed_up["client"].post("/v1/dev/signup", json={"email": "old@example.com", "organization_name": "Old"}).json()
        w3 = billing.get_or_create_wallet(db, org3["organization_id"]).id
        db.query(WalletLedgerEntry).filter_by(wallet_id=w3, type="promotional_credit").update({"reference": None})
        db.commit()
    finally:
        db.close()
    assert all(r["wallet_id"] != w3 for r in _expire(30))
    assert _wallet(org3["organization_id"])[1] == 1_000_000


