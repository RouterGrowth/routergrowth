
import base64
import json

import pytest

PAY_TO = "0x1111111111111111111111111111111111111111"
PAYER = "0xAbCdEfabcdefABCDEFabcdefabcdefABCDEFabcd"
USDC_BASE = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
TX = "0x" + "ab" * 32
URL = "/v1/wallet/topups/x402"


def _session():
    from app.db import SessionLocal
    return SessionLocal()


def _balance(who) -> str:
    r = who["client"].get("/v1/wallet", headers=who["headers"])
    assert r.status_code == 200
    return r.json()["balance"]


def _decode(header: str) -> dict:
    return json.loads(base64.b64decode(header))


class Facilitator:

    def __init__(self):
        self.verified, self.settled = [], []
        self.verify_answer = {"isValid": True, "payer": PAYER}
        self.settle_answer = None
        self.settle_error = None

    def verify(self, payload, required):
        self.verified.append((payload, required))
        return self.verify_answer

    def settle(self, payload, required):
        self.settled.append((payload, required))
        if self.settle_error is not None:
            raise self.settle_error
        if self.settle_answer is not None:
            return self.settle_answer
        transaction = TX if len(self.settled) == 1 else "0x" + f"{len(self.settled):x}".rjust(64, "0")
        return {"success": True, "transaction": transaction, "network": "eip155:8453", "payer": PAYER}


@pytest.fixture()
def paid(signed_up, monkeypatch):
    from app import x402
    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "x402_pay_to", PAY_TO)
    monkeypatch.setattr(settings, "x402_facilitator_url", "https://facilitator.test")
    facilitator = Facilitator()
    monkeypatch.setattr(x402, "verify", facilitator.verify)
    monkeypatch.setattr(x402, "settle", facilitator.settle)
    return {**signed_up, "facilitator": facilitator}


def _terms(who, amount="10") -> dict:
    r = who["client"].post(URL, json={"amount": amount}, headers=who["headers"])
    assert r.status_code == 402, r.text
    return _decode(r.headers["PAYMENT-REQUIRED"])


def _payment(terms: dict, nonce: str = "0x" + "01" * 32, **changed) -> str:
    accepted = {**terms["accepts"][0], **changed.pop("accepted", {})}
    authorization = {"from": PAYER, "to": accepted["payTo"], "value": accepted["amount"],
                     "validAfter": "0", "validBefore": "1790000000", "nonce": nonce,
                     **changed.pop("authorization", {})}
    payload = {"x402Version": 2, "resource": terms["resource"], "accepted": accepted,
               "payload": {"signature": "0x" + "22" * 65, "authorization": authorization}, **changed}
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _pay(who, header: str, amount="10", headers=None):
    return who["client"].post(URL, json={"amount": amount},
                              headers={**(headers or who["headers"]), "PAYMENT-SIGNATURE": header})


def _row(payment_id: str):
    from app.models import X402Payment
    db = _session()
    try:
        return db.get(X402Payment, payment_id)
    finally:
        db.close()


def _only_row():
    from app.models import X402Payment
    db = _session()
    try:
        return db.query(X402Payment).one()
    finally:
        db.close()



def test_closed_until_a_receiving_address_is_set(signed_up):
    r = signed_up["client"].post(URL, json={"amount": "10"}, headers=signed_up["headers"])
    assert r.status_code == 403
    assert r.json()["error"]["message"] == "x402 top-ups are not enabled."


def test_closed_reasons(signed_up, monkeypatch):
    from app import x402
    from app.config import get_settings
    settings = get_settings()
    assert "X402_PAY_TO is not set" in x402.closed_reason()
    monkeypatch.setattr(settings, "x402_pay_to", "0x1234")
    assert "not an address" in x402.closed_reason()
    monkeypatch.setattr(settings, "x402_pay_to", PAY_TO)
    assert "CDP_API_KEY_ID" in x402.closed_reason()
    monkeypatch.setattr(settings, "cdp_api_key_id", "key")
    monkeypatch.setattr(settings, "cdp_api_key_secret", "secret")
    assert x402.closed_reason() is None
    monkeypatch.setattr(settings, "x402_network", "eip155:84532")
    assert x402.closed_reason() is None
    monkeypatch.setattr(settings, "app_env", "production")
    assert "test network" in x402.closed_reason()
    monkeypatch.setattr(settings, "x402_network", "eip155:1")
    assert "is not one of" in x402.closed_reason()


def test_without_a_payment_the_answer_is_the_terms(paid):
    r = paid["client"].post(URL + "?amount=12.50", headers=paid["headers"])
    assert r.status_code == 402
    terms = _decode(r.headers["PAYMENT-REQUIRED"])
    assert terms["x402Version"] == 2
    assert terms["resource"]["url"].endswith("/v1/wallet/topups/x402?amount=12.50")
    assert terms["accepts"] == [{
        "scheme": "exact", "network": "eip155:8453", "asset": USDC_BASE,
        "amount": "12500000",
        "payTo": PAY_TO, "maxTimeoutSeconds": 300,
        "extra": {"name": "USD Coin", "version": "2"},
    }]
    body = r.json()
    assert body["accepts"] == terms["accepts"]
    assert "12.5 USDC on Base" in body["message"]
    assert paid["facilitator"].verified == []
    assert _balance(paid) == "1"


@pytest.mark.parametrize("amount, says", [
    (None, "Say how much"),
    ("", "Say how much"),
    ("ten", "number of dollars"),
    ("0.99", "smallest x402 top-up is $1"),
    ("1000.01", "largest x402 top-up is $1000"),
    ("10.001", "whole cents"),
    ("NaN", "whole cents"),
    ("-10", "smallest"),
])
def test_amounts_outside_the_rules_are_refused(paid, amount, says):
    r = paid["client"].post(URL, json={"amount": amount}, headers=paid["headers"])
    assert r.status_code == 400, r.text
    assert says in r.json()["error"]["message"]


def test_a_number_is_an_amount_too(paid):
    r = paid["client"].post(URL, json={"amount": 25}, headers=paid["headers"])
    assert r.status_code == 402
    assert _decode(r.headers["PAYMENT-REQUIRED"])["accepts"][0]["amount"] == "25000000"


def test_needs_a_key(paid):
    assert paid["client"].post(URL, json={"amount": "10"}).status_code == 401


def test_a_connected_app_cannot_top_up(paid):
    from conftest import run_oauth_flow
    token = run_oauth_flow(paid["client"])["access_token"]
    r = paid["client"].post(URL, json={"amount": "10"}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403



def test_a_settled_payment_credits_the_exact_amount_once(paid):
    terms = _terms(paid)
    header = _payment(terms)
    r = _pay(paid, header)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "credited" and body["amount"] == "10" and body["balance"] == "11"
    assert body["payment"]["transaction"] == TX
    assert body["payment"]["payer"] == PAYER.lower()
    assert _decode(r.headers["PAYMENT-RESPONSE"]) == {
        "success": True, "transaction": TX, "network": "eip155:8453", "payer": PAYER.lower()}
    assert _balance(paid) == "11"

    listed = paid["client"].get("/v1/wallet/transactions", headers=paid["headers"]).json()["items"]
    entry = next(i for i in listed if i["id"] == body["transaction_id"])
    assert entry["type"] == "topup" and entry["amount"] == "10" and entry["reference"] == f"x402:{TX}"
    assert entry["note"] == f"x402 top-up: USDC on Base from {PAYER.lower()}"

    row = _row(body["payment"]["id"])
    assert (row.status, row.transaction, row.amount_micro, row.pay_to) == ("settled", TX, 10_000_000, PAY_TO)
    assert row.organization_id == paid["org"] and row.settled_at is not None

    again = _pay(paid, header)
    assert again.status_code == 200
    assert again.headers["Idempotent-Replay"] == "true"
    assert again.json()["transaction_id"] == body["transaction_id"]
    assert _balance(paid) == "11"
    assert len(paid["facilitator"].settled) == 1


def test_a_topup_past_2147_dollars_is_credited(paid):
    from app import billing
    db = _session()
    wallet = billing.get_or_create_wallet(db, paid["org"])
    billing.credit(db, wallet.id, 1_500_000_000, "manual_adjustment", note="test")
    db.close()
    r = _pay(paid, _payment(_terms(paid, "1000")), amount="1000")
    assert r.status_code == 200, r.text
    assert r.json()["balance"] == "2501"
    assert _balance(paid) == "2501"
    assert _only_row().amount_micro == 1_000_000_000


def test_the_facilitator_is_given_our_terms_not_the_clients(paid):
    terms = _terms(paid)
    _pay(paid, _payment(terms, accepted={"extra": {"name": "USD Coin", "version": "2", "mine": True}}))
    (payload, required), = paid["facilitator"].settled
    assert required == terms["accepts"][0]
    assert payload["accepted"]["extra"]["mine"] is True
    assert paid["facilitator"].verified[0][1] == required


@pytest.mark.parametrize("changed, reason", [
    ({"accepted": {"amount": "1"}}, "invalid_payment_requirements"),
    ({"accepted": {"payTo": "0x" + "9" * 40}}, "invalid_payment_requirements"),
    ({"accepted": {"asset": "0x" + "8" * 40}}, "invalid_payment_requirements"),
    ({"accepted": {"network": "eip155:84532"}}, "invalid_payment_requirements"),
    ({"authorization": {"value": "1"}}, "invalid_payment_requirements"),
    ({"authorization": {"to": "0x" + "9" * 40}}, "invalid_payment_requirements"),
    ({"authorization": {"from": "someone"}}, "invalid_payload"),
    ({"x402Version": 1}, "invalid_x402_version"),
])
def test_a_payment_for_other_terms_never_reaches_the_facilitator(paid, changed, reason):
    r = _pay(paid, _payment(_terms(paid), **changed))
    assert r.status_code == 402, r.text
    assert r.json()["error"] == reason
    assert _decode(r.headers["PAYMENT-REQUIRED"])["error"] == reason
    assert paid["facilitator"].verified == [] and paid["facilitator"].settled == []
    assert _balance(paid) == "1"


def test_the_amount_asked_is_the_amount_paid(paid):
    r = _pay(paid, _payment(_terms(paid, "10")), amount="500")
    assert r.status_code == 402
    assert r.json()["error"] == "invalid_payment_requirements"
    assert paid["facilitator"].verified == []


@pytest.mark.parametrize("header", ["not base64 !", base64.b64encode(b"[1, 2]").decode(),
                                    base64.b64encode(b'{"x402Version": 2}').decode(), "x" * 20_000])
def test_a_header_that_is_no_payment(paid, header):
    r = _pay(paid, header)
    assert r.status_code == 402
    assert r.json()["error"] == "invalid_payload"
    assert paid["facilitator"].verified == []


def test_url_safe_base64_without_padding_is_read(paid):
    header = _payment(_terms(paid))
    header = header.replace("+", "-").replace("/", "_").rstrip("=")
    assert _pay(paid, header).status_code == 200


def test_version_1_is_told_to_use_version_2(paid):
    r = paid["client"].post(URL, json={"amount": "10"}, headers={**paid["headers"], "X-PAYMENT": "abc"})
    assert r.status_code == 402
    assert r.json()["error"] == "invalid_x402_version"



def test_a_refused_payment_takes_nothing_and_may_come_back(paid):
    terms = _terms(paid)
    header = _payment(terms)
    paid["facilitator"].verify_answer = {
        "isValid": False, "invalidReason": "invalid_exact_evm_insufficient_balance", "payer": PAYER,
        "invalidMessage": "The contract function \"transferWithAuthorization\" reverted"}
    r = _pay(paid, header)
    assert r.status_code == 402
    assert r.json()["error"] == "invalid_exact_evm_insufficient_balance"
    assert r.json()["message"] == (f"{PAYER.lower()} does not hold 10 USDC on Base. Nothing was taken: "
                                   "fund the address and send the same request again.")
    assert r.json()["accepts"] == terms["accepts"]
    assert paid["facilitator"].settled == []
    assert _balance(paid) == "1"
    row = _only_row()
    assert row.status == "failed"
    assert row.error == ('invalid_exact_evm_insufficient_balance: '
                         'The contract function "transferWithAuthorization" reverted')

    paid["facilitator"].verify_answer = {"isValid": True, "payer": PAYER}
    r = _pay(paid, header)
    assert r.status_code == 200, r.text
    assert r.json()["payment"]["id"] == row.id
    assert _balance(paid) == "11"
    assert _only_row().status == "settled"


def test_a_transfer_that_fails_on_chain_takes_nothing(paid):
    paid["facilitator"].settle_answer = {"success": False, "errorReason": "transaction_reverted",
                                         "transaction": "", "network": "eip155:8453"}
    r = _pay(paid, _payment(_terms(paid)))
    assert r.status_code == 402
    assert r.json()["error"] == "transaction_reverted"
    assert _balance(paid) == "1"
    assert _only_row().status == "failed"


def test_an_unreachable_facilitator_takes_nothing(paid, monkeypatch):
    from app import x402

    def down(payload, required):
        raise x402.FacilitatorError("verify: ConnectTimeout")
    monkeypatch.setattr(x402, "verify", down)
    r = _pay(paid, _payment(_terms(paid)))
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "provider_error"
    assert "Nothing was taken" in r.json()["error"]["message"]
    assert paid["facilitator"].settled == []
    assert _only_row().status == "failed"


def test_a_settlement_refused_outright_takes_nothing(paid):
    from app import x402
    paid["facilitator"].settle_error = x402.FacilitatorError("settle answered 400: bad request")
    r = _pay(paid, _payment(_terms(paid)))
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "provider_error"
    assert _only_row().status == "failed"
    assert _balance(paid) == "1"




@pytest.mark.parametrize("answer", [
    {"success": True, "transaction": "", "network": "eip155:8453"},
    {"success": True, "transaction": TX, "network": "eip155:1"},
    {"success": True, "network": "eip155:8453"},
])
def test_success_without_a_transfer_to_point_at_is_not_credited(paid, answer):
    paid["facilitator"].settle_answer = answer
    r = _pay(paid, _payment(_terms(paid)))
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "payment_unconfirmed"
    assert _only_row().status == "unknown"
    assert _balance(paid) == "1"


def test_the_older_network_name_in_the_answer_is_the_same_network(paid):
    paid["facilitator"].settle_answer = {"success": True, "transaction": TX, "network": "base", "payer": PAYER}
    assert _pay(paid, _payment(_terms(paid))).status_code == 200
    assert _balance(paid) == "11"




def test_one_transfer_credits_once_whatever_payment_names_it(paid):
    terms = _terms(paid)
    paid["facilitator"].settle_answer = {"success": True, "transaction": TX, "network": "eip155:8453"}
    assert _pay(paid, _payment(terms, nonce="0x" + "01" * 32)).status_code == 200
    r = _pay(paid, _payment(terms, nonce="0x" + "02" * 32))
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "payment_unconfirmed"
    row = _row(r.json()["error"]["details"]["payment_id"])
    assert (row.status, row.error) == ("unknown", f"settled, not credited: {TX} already credited a top-up")
    assert _balance(paid) == "11"


def test_a_settled_payment_is_no_use_to_another_workspace(paid):
    header = _payment(_terms(paid))
    assert _pay(paid, header).status_code == 200
    other = paid["client"].post("/v1/dev/signup", json={"email": "o@other.com", "organization_name": "Other"}).json()
    r = _pay(paid, header, headers={"Authorization": f"Bearer {other['api_key']}"})
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "This payment was already used for a top-up."










class _Stripe:
    created = []
    fail = None

    class PaymentIntent:
        @staticmethod
        def create(**kw):
            if _Stripe.fail:
                raise RuntimeError(_Stripe.fail)
            _Stripe.created.append(kw)
            return {"id": "pi_x402_1", "status": "succeeded"}

    class Customer:
        @staticmethod
        def create(**kw):
            return {"id": "cus_x402"}


@pytest.fixture()
def through_stripe(paid, monkeypatch):
    from app import stripe_gateway
    from app.config import get_settings
    settings = get_settings()
    monkeypatch.setattr(settings, "x402_record_in_stripe", True)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_x")
    monkeypatch.setattr(stripe_gateway, "_stripe", lambda: _Stripe)
    _Stripe.created, _Stripe.fail = [], None
    return paid


def test_a_settled_payment_is_recorded_in_stripe(through_stripe):
    r = _pay(through_stripe, _payment(_terms(through_stripe, "12.50")), amount="12.50")
    assert r.status_code == 200, r.text
    payment_id = r.json()["payment"]["id"]
    assert _Stripe.created == [{
        "amount": 1250, "currency": "usd", "confirm": True, "customer": "cus_x402",
        "description": f"RouterGrowth wallet credit (x402, {payment_id})",
        "payment_method_data": {"type": "crypto"},
        "allowed_payment_method_types": ["crypto"],
        "payment_method_options": {"crypto": {
            "mode": "transaction_verification",
            "transaction_verification_options": {"network": "base", "transaction_hash": TX}}},
        "metadata": {"purpose": "wallet_topup_x402", "organization_id": through_stripe["org"],
                     "amount_micro": "12500000", "x402_payment": payment_id},
        "idempotency_key": f"x402:{TX}",
        "stripe_version": "2026-05-27.preview",
    }]
    row = _row(payment_id)
    assert (row.stripe_payment_intent_id, row.stripe_error) == ("pi_x402_1", None)


def test_the_intent_stripe_makes_never_credits_a_second_time(through_stripe):
    from app import stripe_gateway
    assert _pay(through_stripe, _payment(_terms(through_stripe))).status_code == 200
    db = _session()
    for kind in ("payment_intent.succeeded", "charge.succeeded"):
        event = {"type": kind, "data": {"object": {
            "id": "pi_x402_1", "payment_intent": "pi_x402_1", "amount": 1000, "customer": "cus_x402",
            "metadata": _Stripe.created[0]["metadata"]}}}
        assert stripe_gateway.handle_event(db, event)["handled"] is False
    db.close()
    assert _balance(through_stripe) == "11"






def test_nothing_is_recorded_when_payments_land_in_our_wallet(paid, monkeypatch):
    from app import stripe_gateway
    monkeypatch.setattr(stripe_gateway, "_stripe", lambda: _Stripe)
    _Stripe.created = []
    assert _pay(paid, _payment(_terms(paid))).status_code == 200
    assert _Stripe.created == []



def _topic(address: str) -> str:
    return "0x" + address.lower().removeprefix("0x").rjust(64, "0")


def _receipt(amount=10_000_000, payer=PAYER, to=PAY_TO, asset=USDC_BASE, status="0x1") -> dict:
    transfer = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
    return {"status": status, "logs": [
        {"address": "0x" + "7" * 40, "topics": [transfer, _topic(payer), _topic(to)], "data": hex(amount)},
        {"address": asset.lower(), "topics": [transfer, _topic(payer), _topic(to)],
         "data": "0x" + hex(amount)[2:].rjust(64, "0")},
    ]}


@pytest.mark.parametrize("receipt, found", [
    (_receipt(), True),
    (_receipt(amount=9_999_999), False),
    (_receipt(payer="0x" + "5" * 40), False),
    (_receipt(to="0x" + "5" * 40), False),
    (_receipt(asset="0x" + "5" * 40), False),
    (_receipt(status="0x0"), False),
    (None, False),
])
def test_a_transfer_is_read_from_the_chain_field_by_field(paid, monkeypatch, receipt, found):
    from app import x402
    r = _pay(paid, _payment(_terms(paid)))
    row = _row(r.json()["payment"]["id"])
    asked = []
    monkeypatch.setattr(x402, "_rpc", lambda method, params: asked.append((method, params)) or receipt)
    assert x402.transfer_on_chain(row)[0] is found
    assert asked == [("eth_getTransactionReceipt", [TX])]







class _Http:
    answer = None
    asked = []

    def __init__(self, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def request(self, method, url, json=None, headers=None):
        _Http.asked.append({"method": method, "url": url, "json": json, "headers": headers})
        if isinstance(_Http.answer, Exception):
            raise _Http.answer
        return _Http.answer


def _answer(status: int, body):
    import httpx
    return httpx.Response(status, json=body) if not isinstance(body, str) else httpx.Response(status, text=body)


@pytest.mark.parametrize("answer, maybe_settled", [
    (_answer(500, {"error": "boom"}), True),
    (_answer(502, "bad gateway"), True),
    (_answer(200, "<html>"), True),
    (_answer(200, [1]), True),
    (_answer(400, {"error": "bad payload"}), False),
    (_answer(401, {"error": "bad key"}), False),
])
def test_only_a_broken_settlement_may_have_moved_money(paid, monkeypatch, answer, maybe_settled):
    import importlib
    from app import x402
    x402 = importlib.reload(x402)
    monkeypatch.setattr(x402.httpx, "Client", _Http)
    _Http.answer, _Http.asked = answer, []
    with pytest.raises(x402.FacilitatorError) as settle:
        x402.settle({"p": 1}, {"r": 1})
    assert settle.value.maybe_settled is maybe_settled
    with pytest.raises(x402.FacilitatorError) as verify:
        x402.verify({"p": 1}, {"r": 1})
    assert verify.value.maybe_settled is False
    assert [a["url"] for a in _Http.asked] == ["https://facilitator.test/settle", "https://facilitator.test/verify"]
    assert _Http.asked[0]["json"] == {"x402Version": 2, "paymentPayload": {"p": 1}, "paymentRequirements": {"r": 1}}
    assert _Http.asked[0]["headers"] == {}


def test_a_timeout_while_settling_may_have_moved_money(paid, monkeypatch):
    import importlib

    import httpx
    from app import x402
    x402 = importlib.reload(x402)
    monkeypatch.setattr(x402.httpx, "Client", _Http)
    _Http.answer, _Http.asked = httpx.ReadTimeout("timed out"), []
    with pytest.raises(x402.FacilitatorError) as settle:
        x402.settle({}, {})
    assert settle.value.maybe_settled is True



def _claims(token: str) -> tuple[dict, dict, bytes, bytes]:
    head, body, signature = token.split(".")
    unpad = lambda part: base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    return json.loads(unpad(head)), json.loads(unpad(body)), f"{head}.{body}".encode(), unpad(signature)


def test_the_coinbase_token_is_signed_for_one_route_ed25519():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519

    from app import x402
    key = ed25519.Ed25519PrivateKey.generate()
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    secret = base64.b64encode(seed + public).decode()
    token = x402.cdp_jwt("key-id", secret, "POST", "api.cdp.coinbase.com", "/platform/v2/x402/settle")
    head, claims, signed, signature = _claims(token)
    assert head["alg"] == "EdDSA" and head["kid"] == "key-id" and head["typ"] == "JWT" and head["nonce"]
    assert claims["sub"] == "key-id" and claims["iss"] == "cdp"
    assert claims["uris"] == ["POST api.cdp.coinbase.com/platform/v2/x402/settle"]
    assert claims["exp"] - claims["nbf"] == 120
    key.public_key().verify(signature, signed)


def test_the_coinbase_token_is_signed_for_one_route_es256():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    from app import x402
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                            serialization.NoEncryption()).decode()
    one_line = pem.replace("\n", "\\n")
    token = x402.cdp_jwt("organizations/o/apiKeys/k", one_line, "GET", "api.cdp.coinbase.com",
                         "/platform/v2/x402/supported")
    head, claims, signed, signature = _claims(token)
    assert head["alg"] == "ES256"
    assert claims["uris"] == ["GET api.cdp.coinbase.com/platform/v2/x402/supported"]
    assert len(signature) == 64
    r, s = int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
    key.public_key().verify(encode_dss_signature(r, s), signed, ec.ECDSA(hashes.SHA256()))


def test_the_coinbase_key_goes_to_coinbase_only(signed_up, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from cryptography.hazmat.primitives import serialization

    from app import x402
    from app.config import get_settings
    key = ed25519.Ed25519PrivateKey.generate()
    seed = key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                             serialization.NoEncryption())
    settings = get_settings()
    monkeypatch.setattr(settings, "cdp_api_key_id", "key-id")
    monkeypatch.setattr(settings, "cdp_api_key_secret", base64.b64encode(seed + b"\0" * 32).decode())
    headers = x402._auth_headers("POST", "https://api.cdp.coinbase.com/platform/v2/x402/verify")
    assert _claims(headers["Authorization"].removeprefix("Bearer "))[1]["uris"] == [
        "POST api.cdp.coinbase.com/platform/v2/x402/verify"]
    assert x402._auth_headers("POST", "https://facilitator.test/verify") == {}
    assert x402._auth_headers("POST", "https://cdp.coinbase.com.evil.test/verify") == {}
