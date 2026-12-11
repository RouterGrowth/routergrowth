"""x402 top-ups: an agent pays USDC over HTTP 402 and the wallet is credited."""

import base64
import json
import logging
import re
import secrets
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import httpx
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import billing, referrals
from .config import get_settings
from .errors import err
from .models import Organization, WalletLedgerEntry, X402Payment, utcnow

log = logging.getLogger("routergrowth.x402")

X402_VERSION = 2
PAYMENT_REQUIRED_HEADER = "PAYMENT-REQUIRED"
PAYMENT_SIGNATURE_HEADER = "PAYMENT-SIGNATURE"
PAYMENT_RESPONSE_HEADER = "PAYMENT-RESPONSE"

MAX_TIMEOUT_SECONDS = 300
VERIFY_TIMEOUT = 15.0
SETTLE_TIMEOUT = 60.0
MAX_HEADER_BYTES = 16_384

STRIPE_VERSION = "2026-05-27.preview"

NETWORKS = {
    "eip155:8453": {"name": "Base", "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                    "domain": {"name": "USD Coin", "version": "2"}, "legacy": "base",
                    "stripe": "base", "rpc": "https://mainnet.base.org", "testnet": False},
    "eip155:84532": {"name": "Base Sepolia", "asset": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",
                     "domain": {"name": "USDC", "version": "2"}, "legacy": "base-sepolia",
                     "stripe": None, "rpc": "https://sepolia.base.org", "testnet": True},
}

_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_TRANSACTION = re.compile(r"0x[0-9a-fA-F]{64}")
_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


class Refused(Exception):
    """The payment cannot be taken as sent and nothing moved. The reason goes
    back in the 402 next to the terms, so the client can sign again."""

    def __init__(self, reason: str, message: str):
        self.reason, self.message = reason, message
        super().__init__(message)


class FacilitatorError(Exception):
    """The facilitator could not be reached or did not answer usably.
    maybe_settled: the transfer may have been submitted all the same."""

    def __init__(self, message: str, maybe_settled: bool = False):
        self.maybe_settled = maybe_settled
        super().__init__(message)



def _is_cdp(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return host == "cdp.coinbase.com" or host.endswith(".cdp.coinbase.com")


def closed_reason() -> str | None:
    """Why the top-up cannot take payments; None when it can. For the operator
    (app.smoke.x402), never shown to callers."""
    s = get_settings()
    if not s.x402_pay_to:
        return "X402_PAY_TO is not set"
    if not _ADDRESS.fullmatch(s.x402_pay_to):
        return "X402_PAY_TO is not an address (0x and 40 hex characters)"
    network = NETWORKS.get(s.x402_network)
    if network is None:
        return f"X402_NETWORK {s.x402_network!r} is not one of {', '.join(NETWORKS)}"
    if network["testnet"] and s.app_env == "production":
        return f"X402_NETWORK is {network['name']}, a test network: its USDC is worth nothing and must not buy credit"
    if not s.x402_facilitator_url.startswith("https://"):
        return "X402_FACILITATOR_URL is not an https URL"
    if _is_cdp(s.x402_facilitator_url) and not (s.cdp_api_key_id and s.cdp_api_key_secret):
        return "CDP_API_KEY_ID and CDP_API_KEY_SECRET are not set, and Coinbase's facilitator needs them"
    if s.x402_record_in_stripe and network["stripe"] is None:
        return f"X402_RECORD_IN_STRIPE is on, and Stripe does not take {network['name']}"
    if s.x402_record_in_stripe and not s.stripe_secret_key:
        return "X402_RECORD_IN_STRIPE is on without STRIPE_SECRET_KEY"
    return None


def is_configured() -> bool:
    return closed_reason() is None


def amount_micro_of(amount: str | None) -> int:
    """The top-up in microdollars, from the caller's amount in dollars."""
    s = get_settings()
    low, high = billing.from_micro(s.x402_min_topup_micro), billing.from_micro(s.x402_max_topup_micro)
    if amount is None or not str(amount).strip():
        raise err("invalid_request", f"Say how much to add, in dollars: {{\"amount\": \"10\"}}, "
                                     f"from ${low} to ${high}.")
    try:
        value = Decimal(str(amount).strip())
    except InvalidOperation:
        raise err("invalid_request", "amount is a number of dollars, such as \"10\" or \"12.50\".")
    if not value.is_finite() or value != value.quantize(Decimal("0.01")):
        raise err("invalid_request", "Top-up amounts must be whole cents.")
    micro = int(value * billing.MICRO)
    if micro < s.x402_min_topup_micro:
        raise err("invalid_request", f"The smallest x402 top-up is ${low}.")
    if micro > s.x402_max_topup_micro:
        raise err("invalid_request", f"The largest x402 top-up is ${high} a payment.")
    return micro



def requirements(amount_micro: int) -> dict:
    """What a payment of this top-up must be. The same amount always gives the
    same terms, so the ones the client echoes can be compared with them."""
    s = get_settings()
    network = NETWORKS[s.x402_network]
    return {
        "scheme": "exact",
        "network": s.x402_network,
        "asset": network["asset"],
        "amount": str(amount_micro),
        "payTo": s.x402_pay_to,
        "maxTimeoutSeconds": MAX_TIMEOUT_SECONDS,
        "extra": dict(network["domain"]),
    }


def payment_required(amount_micro: int, resource_url: str, error: str | None = None,
                     message: str | None = None) -> tuple[dict, dict]:
    """(headers, body) of the 402. x402 clients read the header; the body
    carries the same terms for whoever reads the answer."""
    dollars = billing.from_micro(amount_micro)
    network = NETWORKS[get_settings().x402_network]
    terms = {
        "x402Version": X402_VERSION,
        "error": error or f"{PAYMENT_SIGNATURE_HEADER} header is required",
        "resource": {"url": resource_url, "description": f"RouterGrowth wallet credit: ${dollars}",
                     "mimeType": "application/json"},
        "accepts": [requirements(amount_micro)],
    }
    body = dict(terms)
    body["message"] = message or (
        f"Pay {dollars} USDC on {network['name']} to add ${dollars} of credit: repeat this request with "
        f"a {PAYMENT_SIGNATURE_HEADER} header, which any x402 client builds from the {PAYMENT_REQUIRED_HEADER} header.")
    return {PAYMENT_REQUIRED_HEADER: _encode(terms)}, body


def _encode(value: dict) -> str:
    return base64.b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()


def _decode(header: str) -> dict:
    if len(header) > MAX_HEADER_BYTES:
        raise Refused("invalid_payload", f"{PAYMENT_SIGNATURE_HEADER} is larger than a payment.")
    text = header.strip().replace("-", "+").replace("_", "/")
    try:
        payload = json.loads(base64.b64decode(text + "=" * (-len(text) % 4), validate=True))
    except Exception:
        raise Refused("invalid_payload", f"{PAYMENT_SIGNATURE_HEADER} is not base64-encoded JSON.")
    if not isinstance(payload, dict) or not isinstance(payload.get("payload"), dict) \
            or not isinstance(payload.get("accepted"), dict):
        raise Refused("invalid_payload", f"{PAYMENT_SIGNATURE_HEADER} is not an x402 payment: "
                                         "it needs the accepted terms and the signed payload.")
    if payload.get("x402Version") != X402_VERSION:
        raise Refused("invalid_x402_version", f"This endpoint speaks x402 version {X402_VERSION}.")
    return payload


def _same(a, b) -> bool:
    """Equal as the chain reads them: addresses without regard to case."""
    return str(a).lower() == str(b).lower()


def _check(payload: dict, required: dict) -> tuple[str, str]:
    """The payment answers these terms; returns the payer and the nonce of the
    authorization it signed. The facilitator checks the signature itself."""
    accepted = payload["accepted"]
    for field in ("scheme", "network", "amount", "maxTimeoutSeconds"):
        if str(accepted.get(field)) != str(required[field]):
            raise Refused("invalid_payment_requirements",
                          f"The payment answers other terms: {field} is {accepted.get(field)!r}, "
                          f"this top-up needs {required[field]!r}. Ask again without a payment for the terms.")
    for field in ("asset", "payTo"):
        if not _same(accepted.get(field), required[field]):
            raise Refused("invalid_payment_requirements",
                          f"The payment answers other terms: {field} is {accepted.get(field)!r}, "
                          f"this top-up needs {required[field]!r}.")
    signed = payload["payload"].get("authorization") or payload["payload"].get("permit2Authorization")
    if not isinstance(signed, dict):
        raise Refused("unsupported_scheme", "The payment carries no transfer authorization.")
    payer, nonce = signed.get("from"), signed.get("nonce")
    if not isinstance(payer, str) or not _ADDRESS.fullmatch(payer) or not nonce:
        raise Refused("invalid_payload", "The authorization names no payer address or no nonce.")
    if "authorization" in payload["payload"]:
        if not _same(signed.get("to"), required["payTo"]) or str(signed.get("value")) != required["amount"]:
            raise Refused("invalid_payment_requirements",
                          "The signed authorization is for another recipient or another amount.")
    return payer.lower(), str(nonce).lower()



def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def cdp_jwt(key_id: str, key_secret: str, method: str, host: str, path: str) -> str:
    """The bearer token Coinbase's API expects: signed with the CDP API key,
    good for this one method and path for two minutes. Both key formats CDP
    hands out work: Ed25519 (base64) and EC P-256 (PEM)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    secret = key_secret.replace("\\n", "\n").strip()
    if "BEGIN" in secret:
        key = serialization.load_pem_private_key(secret.encode(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ValueError("CDP_API_KEY_SECRET is a PEM key of a kind CDP does not issue")
    else:
        raw = base64.b64decode(secret)
        if len(raw) != 64:
            raise ValueError("CDP_API_KEY_SECRET is neither a PEM EC key nor a base64 Ed25519 key")
        key = ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32])
    algorithm = "ES256" if isinstance(key, ec.EllipticCurvePrivateKey) else "EdDSA"
    now = int(time.time())
    header = {"alg": algorithm, "kid": key_id, "typ": "JWT", "nonce": secrets.token_hex(8)}
    claims = {"sub": key_id, "iss": "cdp", "nbf": now, "exp": now + 120, "uris": [f"{method} {host}{path}"]}
    signing_input = ".".join(_b64url(json.dumps(part, separators=(",", ":")).encode())
                             for part in (header, claims)).encode()
    if algorithm == "EdDSA":
        signature = key.sign(signing_input)
    else:
        r, s = decode_dss_signature(key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
        signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input.decode()}.{_b64url(signature)}"


def _auth_headers(method: str, url: str) -> dict:
    s = get_settings()
    if not (_is_cdp(url) and s.cdp_api_key_id and s.cdp_api_key_secret):
        return {}
    parsed = urlparse(url)
    return {"Authorization": "Bearer " + cdp_jwt(s.cdp_api_key_id, s.cdp_api_key_secret,
                                                 method, parsed.netloc, parsed.path)}


def _ask(path: str, body: dict | None, timeout: float, moves_money: bool = False) -> dict:
    """One call to the facilitator. A refusal it states (4xx) moved nothing;
    a broken settle call (no answer, 5xx, unreadable) may have."""
    url = f"{get_settings().x402_facilitator_url.rstrip('/')}/{path}"
    method = "GET" if body is None else "POST"
    try:
        headers = _auth_headers(method, url)
    except Exception as exc:
        raise FacilitatorError(f"could not sign the facilitator request: {exc}")
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.request(method, url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise FacilitatorError(f"{path}: {type(exc).__name__}: {exc}", maybe_settled=moves_money)
    if response.status_code != 200:
        raise FacilitatorError(f"{path} answered {response.status_code}: {response.text[:300]}",
                               maybe_settled=moves_money and response.status_code >= 500)
    try:
        answer = response.json()
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise FacilitatorError(f"{path} answered something unreadable: {response.text[:300]}",
                               maybe_settled=moves_money)
    return answer


def _request(payload: dict, required: dict) -> dict:
    return {"x402Version": X402_VERSION, "paymentPayload": payload, "paymentRequirements": required}


def verify(payload: dict, required: dict) -> dict:
    """{isValid, invalidReason, payer}: the signature, the balance and the
    nonce, checked against the chain. Moves nothing."""
    return _ask("verify", _request(payload, required), VERIFY_TIMEOUT)


def settle(payload: dict, required: dict) -> dict:
    """{success, transaction, network, payer, errorReason}: the transfer, submitted and confirmed."""
    return _ask("settle", _request(payload, required), SETTLE_TIMEOUT, moves_money=True)


def supported() -> dict:
    """The schemes and networks the facilitator settles ({kinds: [...]})."""
    return _ask("supported", None, VERIFY_TIMEOUT)



def _claim(db: Session, organization_id: str, api_key_id: str | None, required: dict,
           payer: str, nonce: str, amount_micro: int) -> tuple[X402Payment, bool]:
    """The row of this authorization, claimed for this request. (row, True) is
    a payment that already settled for this workspace, shown again."""
    row = X402Payment(organization_id=organization_id, api_key_id=api_key_id, network=required["network"],
                      asset=required["asset"], pay_to=required["payTo"], payer=payer, nonce=nonce,
                      amount_micro=amount_micro, status="settling")
    db.add(row)
    try:
        db.commit()
        return row, False
    except IntegrityError:
        db.rollback()
    seen = (db.query(X402Payment).filter_by(network=required["network"], payer=payer, nonce=nonce)
            .populate_existing().one())
    if seen.status == "settled":
        if seen.organization_id != organization_id:
            raise err("conflict", "This payment was already used for a top-up.")
        return seen, True
    if seen.status == "failed":
        took = db.execute(update(X402Payment)
                          .where(X402Payment.id == seen.id, X402Payment.status == "failed")
                          .values(status="settling", organization_id=organization_id, api_key_id=api_key_id,
                                  asset=required["asset"], pay_to=required["payTo"],
                                  amount_micro=amount_micro, error=None, updated_at=utcnow()))
        db.commit()
        if took.rowcount == 1:
            db.refresh(seen)
            return seen, False
    raise err("conflict",
              "This payment is being settled, or its outcome is not known yet. Do not sign another payment "
              "for the same top-up: read GET /v1/wallet/transactions in a minute, and if the credit is not "
              f"there write to hello@routergrowth.com with the payment id {seen.id}.",
              {"payment_id": seen.id, "status": seen.status})


def _mark(db: Session, row: X402Payment, status: str, error: str | None, transaction: str | None = None) -> None:
    row.status, row.error, row.updated_at = status, (error or "")[:500] or None, utcnow()
    if transaction:
        row.transaction = transaction
    db.commit()


def _unconfirmed(row: X402Payment):
    return err("payment_unconfirmed",
               "The payment was sent for settlement and its outcome is not known. It may have gone through: do "
               "not pay again. The credit is added once the transfer is confirmed; if GET /v1/wallet/transactions "
               f"does not show it within the hour, write to hello@routergrowth.com with the payment id {row.id}.",
               {"payment_id": row.id})


def _why(reason: str, row: X402Payment) -> str:
    """The refusal in words. The facilitator's own message is a contract call
    dump; it stays on the row for the operator."""
    network = NETWORKS[row.network]["name"]
    if "insufficient" in reason:
        return (f"{row.payer} does not hold {billing.from_micro(row.amount_micro)} USDC on {network}. "
                "Nothing was taken: fund the address and send the same request again.")
    if "valid_before" in reason or "expired" in reason:
        return "The authorization expired before it was settled. Nothing was taken: sign a new payment."
    return f"The payment was refused ({reason}). Nothing was taken: sign a new payment for the terms below."


def credit(db: Session, row: X402Payment, transaction: str) -> WalletLedgerEntry:
    """Credit the wallet for a transfer that happened. The row turns settled
    in the ledger entry's own commit. A transfer credits once: a second
    payment naming a transaction the ledger already holds is refused."""
    reference = f"x402:{transaction}"
    if db.query(WalletLedgerEntry.id).filter_by(reference=reference).first():
        raise ValueError(f"{transaction} already credited a top-up")
    wallet = billing.get_or_create_wallet(db, row.organization_id)
    row.status, row.transaction, row.error = "settled", transaction, None
    row.settled_at = row.updated_at = utcnow()
    entry = billing.credit(db, wallet.id, row.amount_micro, "topup", reference=reference,
                           note=f"x402 top-up: USDC on {NETWORKS[row.network]['name']} from {row.payer}")
    _after_credit(db, row, reference)
    return entry


def _after_credit(db: Session, row: X402Payment, reference: str) -> None:
    """What follows every deposit. None of it can undo or block the credit."""
    try:
        referrals.record_cards(db, row.organization_id, {f"x402:{row.payer}"})
        referrals.unlink_shared_payers(db, row.organization_id)
    except Exception:
        db.rollback()
        log.exception("referral payer check failed org=%s", row.organization_id)
    try:
        referrals.maybe_grant_deposit_bonus(db, row.organization_id, row.amount_micro, reference)
    except Exception:
        db.rollback()
        log.exception("referral bonus check failed org=%s", row.organization_id)
    try:
        record_in_stripe(db, row)
    except Exception:
        db.rollback()
        log.exception("stripe recording failed payment=%s", row.id)


def topup(db: Session, organization: Organization, api_key_id: str | None,
          amount_micro: int, header: str) -> tuple[dict, dict]:
    """Take the payment in the header for this top-up: (headers, body) of the
    200. Raises Refused when the payment cannot be taken and nothing moved."""
    required = requirements(amount_micro)
    payload = _decode(header)
    payer, nonce = _check(payload, required)
    row, again = _claim(db, organization.id, api_key_id, required, payer, nonce, amount_micro)
    if again:
        return receipt(db, row, replay=True)

    try:
        checked = verify(payload, required)
    except FacilitatorError as exc:
        _mark(db, row, "failed", str(exc))
        log.error("x402 verify failed payment=%s: %s", row.id, exc)
        raise err("provider_error", "The payment could not be checked right now. Nothing was taken: "
                                    "send the same request again in a moment.")
    if checked.get("isValid") is not True:
        reason = str(checked.get("invalidReason") or "invalid_payment")
        _mark(db, row, "failed", f"{reason}: {checked.get('invalidMessage') or ''}".rstrip(": "))
        raise Refused(reason, _why(reason, row))

    try:
        settled = settle(payload, required)
    except FacilitatorError as exc:
        if not exc.maybe_settled:
            _mark(db, row, "failed", str(exc))
            log.error("x402 settle refused payment=%s: %s", row.id, exc)
            raise err("provider_error", "The payment could not be settled right now. Nothing was taken: "
                                        "send the same request again in a moment.")
        _mark(db, row, "unknown", str(exc))
        log.error("x402 settlement outcome unknown payment=%s org=%s payer=%s amount_micro=%s: %s",
                  row.id, row.organization_id, payer, amount_micro, exc)
        raise _unconfirmed(row)
    if settled.get("success") is not True:
        reason = str(settled.get("errorReason") or "settlement_failed")
        _mark(db, row, "failed", f"{reason}: {settled.get('errorMessage') or ''}".rstrip(": "))
        raise Refused(reason, _why(reason, row))

    transaction = str(settled.get("transaction") or "")
    network = NETWORKS[required["network"]]
    if not transaction or settled.get("network") not in (required["network"], network["legacy"]):
        _mark(db, row, "unknown", f"settle answered success without a usable transfer: {json.dumps(settled)[:300]}",
              transaction or None)
        log.error("x402 settle answer unusable payment=%s: %s", row.id, settled)
        raise _unconfirmed(row)
    if settled.get("payer") and not _same(settled["payer"], payer):
        log.warning("x402 payment=%s signed by %s, settled from %s", row.id, payer, settled["payer"])
    try:
        credit(db, row, transaction)
    except Exception as exc:
        db.rollback()
        log.exception("x402 credit failed after settlement payment=%s transaction=%s", row.id, transaction)
        _mark(db, row, "unknown", f"settled, not credited: {exc}", transaction)
        raise _unconfirmed(row)
    return receipt(db, row)


def receipt(db: Session, row: X402Payment, replay: bool = False) -> tuple[dict, dict]:
    wallet = billing.get_or_create_wallet(db, row.organization_id)
    db.refresh(wallet)
    entry = db.query(WalletLedgerEntry).filter_by(type="topup", reference=row.reference).first()
    headers = {PAYMENT_RESPONSE_HEADER: _encode({"success": True, "transaction": row.transaction,
                                                 "network": row.network, "payer": row.payer})}
    if replay:
        headers["Idempotent-Replay"] = "true"
    return headers, {
        "status": "credited",
        "amount": billing.from_micro(row.amount_micro),
        "currency": "USD",
        "balance": billing.from_micro(wallet.balance_micro),
        "transaction_id": entry.id if entry else None,
        "payment": {"id": row.id, "network": row.network, "asset": "USDC",
                    "payer": row.payer, "transaction": row.transaction},
    }



def record_in_stripe(db: Session, row: X402Payment) -> str | None:
    """Tell Stripe about a transfer that reached its deposit address. Stripe
    reads the transaction itself (transaction_verification) and books the
    amount to the balance in USD. Returns the PaymentIntent id; a failure is
    kept on the row for python -m app.ops.x402 record-stripe to retry."""
    from . import stripe_gateway

    s = get_settings()
    if not s.x402_record_in_stripe or not stripe_gateway.is_configured() or row.status != "settled":
        return row.stripe_payment_intent_id
    if row.stripe_payment_intent_id and not row.stripe_error:
        return row.stripe_payment_intent_id
    organization = db.get(Organization, row.organization_id)
    try:
        intent = stripe_gateway._plain(stripe_gateway._stripe().PaymentIntent.create(
            amount=row.amount_micro // 10_000,
            currency="usd",
            confirm=True,
            customer=stripe_gateway.get_or_create_customer(db, organization),
            description=f"RouterGrowth wallet credit (x402, {row.id})",
            payment_method_data={"type": "crypto"},
            allowed_payment_method_types=["crypto"],
            payment_method_options={"crypto": {
                "mode": "transaction_verification",
                "transaction_verification_options": {"network": NETWORKS[row.network]["stripe"],
                                                     "transaction_hash": row.transaction}}},
            metadata={"purpose": "wallet_topup_x402", "organization_id": row.organization_id,
                      "amount_micro": str(row.amount_micro), "x402_payment": row.id},
            idempotency_key=f"x402:{row.transaction}",
            stripe_version=STRIPE_VERSION,
        ))
    except Exception as exc:
        db.rollback()
        row.stripe_error, row.updated_at = f"{type(exc).__name__}: {exc}"[:500], utcnow()
        db.commit()
        log.error("x402 payment=%s not recorded in Stripe: %s", row.id, exc)
        return None
    row.stripe_payment_intent_id = intent["id"]
    row.stripe_error = None if intent.get("status") == "succeeded" else f"PaymentIntent is {intent.get('status')}"
    row.updated_at = utcnow()
    db.commit()
    return intent["id"]


def create_stripe_deposit_address() -> dict:
    """A Stripe address that takes USDC on the configured network: the value
    for X402_PAY_TO when payments settle through Stripe."""
    from . import stripe_gateway

    import stripe
    network = NETWORKS[get_settings().x402_network]["stripe"]
    if network is None:
        raise ValueError(f"Stripe does not take {NETWORKS[get_settings().x402_network]['name']}")
    client = stripe.StripeClient(get_settings().stripe_secret_key, stripe_version=STRIPE_VERSION)
    response = client.raw_request("post", "/v1/crypto/deposit_addresses", network=network)
    return stripe_gateway._plain(client.deserialize(response, api_mode="V1"))



def _rpc(method: str, params: list):
    s = get_settings()
    url = s.x402_rpc_url or NETWORKS[s.x402_network]["rpc"]
    with httpx.Client(timeout=VERIFY_TIMEOUT) as client:
        response = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    response.raise_for_status()
    answer = response.json()
    if answer.get("error"):
        raise RuntimeError(f"{method}: {answer['error']}")
    return answer.get("result")


def transfer_on_chain(row: X402Payment, transaction: str | None = None) -> tuple[bool, str]:
    """Whether the transaction moved this payment's USDC from its payer to the
    receiving address: (found, what was seen). Reads a node, trusts nobody's
    summary of the transfer."""
    transaction = transaction or row.transaction
    if not transaction or not _TRANSACTION.fullmatch(transaction):
        return False, "no transaction hash to look up"
    if row.network != get_settings().x402_network:
        return False, f"the payment is on {row.network}, the node read is for {get_settings().x402_network}"
    found = _rpc("eth_getTransactionReceipt", [transaction])
    if not found:
        return False, "the network knows no such transaction"
    if int(found.get("status") or "0x0", 16) != 1:
        return False, "the transaction reverted"
    for entry in found.get("logs") or []:
        topics = entry.get("topics") or []
        if (_same(entry.get("address"), row.asset) and len(topics) == 3 and topics[0] == _TRANSFER_TOPIC
                and _same("0x" + topics[1][-40:], row.payer) and _same("0x" + topics[2][-40:], row.pay_to)
                and int(entry.get("data") or "0x0", 16) == row.amount_micro):
            return True, f"{billing.from_micro(row.amount_micro)} USDC from {row.payer} to {row.pay_to}"
    return False, "the transaction holds no USDC transfer of that amount from the payer to the receiving address"
