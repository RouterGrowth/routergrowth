"""Wallet service: immutable ledger, integer microdollars, reserve → settle/release."""

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from .config import get_settings
from .errors import err
from .models import WalletAccount, WalletLedgerEntry, WalletReservation

MICRO = 1_000_000
UNFUNDED = "unfunded"


def to_micro(amount: str | float | Decimal) -> int:
    return int((Decimal(str(amount)) * MICRO).to_integral_value())


def from_micro(micro: int) -> str:
    d = Decimal(micro) / MICRO
    s = f"{d:.6f}".rstrip("0").rstrip(".")
    return s if s else "0"


def get_or_create_wallet(db: Session, organization_id: str) -> WalletAccount:
    wallet = db.query(WalletAccount).filter_by(organization_id=organization_id).first()
    if wallet is None:
        wallet = WalletAccount(organization_id=organization_id)
        db.add(wallet)
        db.commit()
    return wallet


def _locked(db: Session, wallet_id: str) -> WalletAccount:
    """The wallet row, locked and re-read from the database (see the module
    docstring: the session's cached copy may predate other sessions' commits)."""
    return (db.query(WalletAccount).filter_by(id=wallet_id)
            .populate_existing().with_for_update().one())


def _locked_reservation(db: Session, reservation_id: str) -> WalletReservation:
    return (db.query(WalletReservation).filter_by(id=reservation_id)
            .populate_existing().with_for_update().one())


def available_micro(wallet: WalletAccount) -> int:
    return wallet.balance_micro - wallet.reserved_micro


def unlimited_orgs() -> set[str]:
    """Named in the deployment's environment, by workspace id. Nothing a caller
    sends can reach this: no column, no route, no email match."""
    return {o.strip() for o in get_settings().unlimited_org_ids.split(",") if o.strip()}


def unlimited(organization_id: str | None) -> bool:
    """UNLIMITED_ORG_IDS=* (self-hosting) runs every workspace without a wallet."""
    orgs = unlimited_orgs()
    return "*" in orgs or organization_id in orgs


def covers(wallet: WalletAccount, amount_micro: int) -> bool:
    """May this wallet take on this amount? available_micro stays the real money
    (a partner's transfer spends it, so it must not read as unlimited)."""
    return available_micro(wallet) >= amount_micro or unlimited(wallet.organization_id)


def credit(db: Session, wallet_id: str, amount_micro: int, type_: str,
           reference: str | None = None, note: str | None = None, commit: bool = True) -> WalletLedgerEntry:
    """commit=False leaves the entry in the caller's transaction, for a move
    that must land with another one (partner.py's transfers)."""
    if amount_micro <= 0:
        raise err("invalid_request", "Credit amounts must be positive.")
    wallet = _locked(db, wallet_id)
    wallet.balance_micro += amount_micro
    entry = WalletLedgerEntry(
        wallet_id=wallet.id, type=type_, amount_micro=amount_micro,
        balance_after_micro=wallet.balance_micro, reference=reference, note=note,
    )
    db.add(entry)
    if commit:
        db.commit()
    return entry


def debit(db: Session, wallet_id: str, amount_micro: int, type_: str,
          reference: str | None = None, note: str | None = None, commit: bool = True) -> WalletLedgerEntry:
    """Compensating debit (refund, chargeback). May take the balance negative:
    a refund of already-spent funds is a debt, not an error. commit as in credit."""
    if amount_micro <= 0:
        raise err("invalid_request", "Debit amounts must be positive.")
    wallet = _locked(db, wallet_id)
    wallet.balance_micro -= amount_micro
    entry = WalletLedgerEntry(
        wallet_id=wallet.id, type=type_, amount_micro=-amount_micro,
        balance_after_micro=wallet.balance_micro, reference=reference, note=note,
    )
    db.add(entry)
    if commit:
        db.commit()
    return entry


def reserve(db: Session, wallet_id: str, run_id: str, amount_micro: int) -> WalletReservation:
    """Hold the maximum billable amount before the provider call (brief §9)."""
    if amount_micro < 0:
        raise err("invalid_request", "Reservation amounts cannot be negative.")
    wallet = _locked(db, wallet_id)
    if unlimited(wallet.organization_id):
        reservation = WalletReservation(wallet_id=wallet.id, run_id=run_id, amount_micro=amount_micro, status=UNFUNDED)
        db.add(reservation)
        db.commit()
        return reservation
    if available_micro(wallet) < amount_micro:
        from . import pay_links
        raise pay_links.refusal(db, wallet.organization_id,
                                f"Available balance ${from_micro(available_micro(wallet))} is below the "
                                f"${from_micro(amount_micro)} this call holds.", amount_micro,
                                {"balance": from_micro(available_micro(wallet)), "required": from_micro(amount_micro)})
    wallet.reserved_micro += amount_micro
    reservation = WalletReservation(wallet_id=wallet.id, run_id=run_id, amount_micro=amount_micro)
    db.add(reservation)
    db.add(WalletLedgerEntry(
        wallet_id=wallet.id, type="reservation", amount_micro=-amount_micro,
        balance_after_micro=wallet.balance_micro, reference=run_id,
        note="hold; releases or settles on completion",
    ))
    db.commit()
    return reservation


def _close_unfunded(db: Session, reservation: WalletReservation, charged_micro: int) -> WalletReservation:
    """Same bounds and once-only rule as a real hold, on the row alone."""
    if reservation.closed_at is not None:
        raise err("internal_error", f"Reservation {reservation.id} already closed; a run can never settle twice.")
    if charged_micro < 0 or charged_micro > reservation.amount_micro:
        raise err("internal_error", "Settlement must be between zero and the reserved amount.")
    reservation.settled_micro = charged_micro
    reservation.closed_at = datetime.now(timezone.utc)
    db.commit()
    return reservation


def settle(db: Session, reservation_id: str, charged_micro: int) -> WalletReservation:
    """Charge the actual amount (≤ reservation) and release the remainder."""
    reservation = _locked_reservation(db, reservation_id)
    if reservation.status == UNFUNDED:
        return _close_unfunded(db, reservation, charged_micro)
    if reservation.status != "held":
        raise err("internal_error", f"Reservation {reservation.id} already {reservation.status}; a run can never settle twice.")
    if charged_micro < 0 or charged_micro > reservation.amount_micro:
        raise err("internal_error", "Settlement must be between zero and the reserved amount.")
    wallet = _locked(db, reservation.wallet_id)
    wallet.reserved_micro -= reservation.amount_micro
    wallet.balance_micro -= charged_micro
    reservation.status = "settled"
    reservation.settled_micro = charged_micro
    reservation.closed_at = datetime.now(timezone.utc)
    if charged_micro > 0:
        db.add(WalletLedgerEntry(
            wallet_id=wallet.id, type="usage_charge", amount_micro=-charged_micro,
            balance_after_micro=wallet.balance_micro, reference=reservation.run_id,
        ))
    released = reservation.amount_micro - charged_micro
    if released > 0:
        db.add(WalletLedgerEntry(
            wallet_id=wallet.id, type="reservation_release", amount_micro=released,
            balance_after_micro=wallet.balance_micro, reference=reservation.run_id,
            note="unused portion of hold returned",
        ))
    db.commit()
    return reservation


def charge_seat(db: Session, wallet: WalletAccount, amount_micro: int, reference: str, note: str) -> None:
    """A month's rental: a debit, or on an unlimited workspace only the commit
    of the clock the caller already moved. Commits either way."""
    if unlimited(wallet.organization_id) or amount_micro <= 0:
        db.commit()
        return
    debit(db, wallet.id, amount_micro, "subscription_charge", reference=reference, note=note)


def seat_result(organization_id: str) -> str:
    return "not charged, unlimited workspace" if unlimited(organization_id) else "charged"


def release(db: Session, reservation_id: str) -> WalletReservation:
    """Release the full hold — failed or unmatched calls are not charged."""
    reservation = _locked_reservation(db, reservation_id)
    if reservation.status == UNFUNDED:
        return _close_unfunded(db, reservation, 0)
    if reservation.status != "held":
        raise err("internal_error", f"Reservation {reservation.id} already {reservation.status}.")
    wallet = _locked(db, reservation.wallet_id)
    wallet.reserved_micro -= reservation.amount_micro
    reservation.status = "released"
    reservation.settled_micro = 0
    reservation.closed_at = datetime.now(timezone.utc)
    db.add(WalletLedgerEntry(
        wallet_id=wallet.id, type="reservation_release", amount_micro=reservation.amount_micro,
        balance_after_micro=wallet.balance_micro, reference=reservation.run_id,
        note="full hold returned; call not billable",
    ))
    db.commit()
    return reservation
