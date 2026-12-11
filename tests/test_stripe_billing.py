

def _session():
    from app.db import SessionLocal
    return SessionLocal()


def _balance(signed_up) -> str:
    r = signed_up["client"].get("/v1/wallet", headers=signed_up["headers"])
    assert r.status_code == 200
    return r.json()["balance"]


def _topup_event(org_id: str, amount_micro: int, payment_intent: str = "pi_test_1") -> dict:
    return {
        "type": "checkout.session.completed",
        "data": {"object": {
            "id": "cs_test_1",
            "payment_status": "paid",
            "payment_intent": payment_intent,
            "metadata": {"purpose": "wallet_topup", "organization_id": org_id,
                         "amount_micro": str(amount_micro)},
        }},
    }


def test_checkout_completed_credits_once(signed_up):
    from app import stripe_gateway
    before = _balance(signed_up)
    db = _session()
    event = _topup_event(signed_up["org"], 25_000_000)
    assert stripe_gateway.handle_event(db, event)["outcome"] == "credited"
    assert stripe_gateway.handle_event(db, event)["outcome"] == "duplicate"
    event["type"] = "checkout.session.async_payment_succeeded"
    assert stripe_gateway.handle_event(db, event)["outcome"] == "duplicate"
    db.close()
    after = _balance(signed_up)
    assert float(after) - float(before) == 25.0


def test_unpaid_session_not_credited(signed_up):
    from app import stripe_gateway
    db = _session()
    event = _topup_event(signed_up["org"], 25_000_000)
    event["data"]["object"]["payment_status"] = "unpaid"
    assert stripe_gateway.handle_event(db, event)["handled"] is False
    db.close()


def test_auto_topup_invoice_paid_credits_once(signed_up):
    from app import stripe_gateway
    before = _balance(signed_up)
    db = _session()
    event = {
        "type": "invoice.paid",
        "data": {"object": {
            "id": "in_test_1", "amount_paid": 2000, "currency": "usd",
            "metadata": {"purpose": "wallet_auto_topup", "organization_id": signed_up["org"],
                         "amount_micro": "20000000"},
        }},
    }
    assert stripe_gateway.handle_event(db, event)["outcome"] == "credited"
    assert stripe_gateway.handle_event(db, event)["outcome"] == "duplicate"
    db.close()
    assert float(_balance(signed_up)) - float(before) == 20.0


def test_zero_or_mismatched_invoice_never_credits(signed_up):
    from app import stripe_gateway
    from app.models import AutoTopupSetting
    before = _balance(signed_up)
    db = _session()
    stripe_gateway.get_auto_topup(db, signed_up["org"])
    for paid, currency in ((0, "eur"), (0, "usd"), (1500, "usd"), (2000, "eur")):
        event = {
            "type": "invoice.paid",
            "data": {"object": {
                "id": f"in_test_{paid}_{currency}", "amount_paid": paid, "currency": currency,
                "metadata": {"purpose": "wallet_auto_topup", "organization_id": signed_up["org"],
                             "amount_micro": "20000000"},
            }},
        }
        assert stripe_gateway.handle_event(db, event)["outcome"] == "amount_mismatch"
    setting = db.query(AutoTopupSetting).filter_by(organization_id=signed_up["org"]).one()
    assert "not credited" in setting.last_error
    db.close()
    assert _balance(signed_up) == before


def test_successful_refill_clears_last_error(signed_up):
    from app import stripe_gateway
    from app.models import AutoTopupSetting
    db = _session()
    setting = stripe_gateway.get_auto_topup(db, signed_up["org"])
    setting.last_error = "You cannot combine currencies on a single invoice."
    db.commit()
    event = {
        "type": "invoice.paid",
        "data": {"object": {
            "id": "in_test_clears", "amount_paid": 2000, "currency": "usd",
            "metadata": {"purpose": "wallet_auto_topup", "organization_id": signed_up["org"],
                         "amount_micro": "20000000"},
        }},
    }
    assert stripe_gateway.handle_event(db, event)["outcome"] == "credited"
    db.expire_all()
    setting = db.query(AutoTopupSetting).filter_by(organization_id=signed_up["org"]).one()
    assert setting.last_error is None
    db.close()


def test_checkout_subtotal_must_match(signed_up):
    from app import stripe_gateway
    before = _balance(signed_up)
    db = _session()
    event = _topup_event(signed_up["org"], 20_000_000, payment_intent="pi_mismatch")
    event["data"]["object"]["amount_subtotal"] = 500
    assert stripe_gateway.handle_event(db, event)["outcome"] == "amount_mismatch"
    db.close()
    assert _balance(signed_up) == before


class _FakeStripe:
    calls: list = []

    class Customer:
        @staticmethod
        def create(**kw):
            return {"id": "cus_fake"}

    class Invoice:
        @staticmethod
        def create(**kw):
            _FakeStripe.calls.append(("invoice.create", kw))
            return {"id": "in_fake"}

        @staticmethod
        def retrieve(invoice_id):
            return {"id": invoice_id, "status": "draft"}

        @staticmethod
        def delete(invoice_id):
            _FakeStripe.calls.append(("invoice.delete", invoice_id))

    class InvoiceItem:
        @staticmethod
        def create(**kw):
            raise RuntimeError("You cannot combine currencies on a single invoice.")


def test_failed_refill_discards_its_draft_invoice(signed_up, monkeypatch):
    from app import stripe_gateway
    from app.config import Settings
    from app.models import AutoTopupSetting
    monkeypatch.setattr(stripe_gateway, "get_settings", lambda: Settings(stripe_secret_key="sk_test_x"))
    monkeypatch.setattr(stripe_gateway, "_stripe", lambda: _FakeStripe)
    _FakeStripe.calls.clear()
    db = _session()
    setting = stripe_gateway.get_auto_topup(db, signed_up["org"])
    setting.enabled, setting.threshold_micro, setting.amount_micro = True, 10_000_000_000, 20_000_000
    db.commit()
    stripe_gateway.maybe_auto_topup(db, signed_up["org"])
    db.refresh(setting)
    assert "combine currencies" in setting.last_error
    assert _FakeStripe.calls[0][1]["currency"] == "usd"
    assert ("invoice.delete", "in_fake") in _FakeStripe.calls
    db.close()


def _card_declined():
    import stripe
    return stripe.CardError("Your card was declined.", None, "card_declined", http_status=402, json_body={
        "error": {"type": "card_error", "code": "card_declined", "decline_code": "do_not_honor",
                  "message": "Your card was declined.",
                  "payment_method": {"id": "pm_amex", "card": {"display_brand": "american_express",
                                                               "last4": "1008"}}}})


class _DecliningStripe:
    calls: list = []

    class Customer:
        @staticmethod
        def create(**kw):
            return {"id": "cus_fake"}

    class Invoice:
        @staticmethod
        def create(**kw):
            _DecliningStripe.calls.append(("invoice.create", kw))
            return {"id": "in_declined"}

        @staticmethod
        def finalize_invoice(invoice_id):
            return {"id": invoice_id, "status": "open", "amount_due": 10000}

        @staticmethod
        def pay(invoice_id):
            raise _card_declined()

        @staticmethod
        def retrieve(invoice_id):
            return {"id": invoice_id, "status": "open"}

        @staticmethod
        def void_invoice(invoice_id):
            _DecliningStripe.calls.append(("invoice.void", invoice_id))

    class InvoiceItem:
        @staticmethod
        def create(**kw):
            return {"id": "ii_fake"}


def test_declined_refill_names_the_card_and_backs_off(signed_up, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app import stripe_gateway
    from app.config import Settings
    monkeypatch.setattr(stripe_gateway, "get_settings", lambda: Settings(stripe_secret_key="sk_test_x"))
    monkeypatch.setattr(stripe_gateway, "_stripe", lambda: _DecliningStripe)
    _DecliningStripe.calls.clear()
    db = _session()
    setting = stripe_gateway.get_auto_topup(db, signed_up["org"])
    setting.enabled, setting.threshold_micro, setting.amount_micro = True, 10_000_000_000, 100_000_000
    db.commit()
    stripe_gateway.maybe_auto_topup(db, signed_up["org"])
    db.refresh(setting)
    assert "American Express ending 1008 was declined by the bank (do_not_honor)" in setting.last_error
    assert "in_declined" in setting.last_error
    assert ("invoice.void", "in_declined") in _DecliningStripe.calls

    reason = setting.last_error
    failed = {"type": "invoice.payment_failed", "data": {"object": {
        "id": "in_declined", "metadata": {"purpose": "wallet_auto_topup",
                                          "organization_id": signed_up["org"], "amount_micro": "100000000"}}}}
    assert stripe_gateway.handle_event(db, failed)["outcome"] == "recorded_failure"
    db.refresh(setting)
    assert setting.last_error == reason

    setting.last_attempt_at = datetime.now(timezone.utc) - timedelta(minutes=11)
    db.commit()
    stripe_gateway.maybe_auto_topup(db, signed_up["org"])
    assert sum(1 for c in _DecliningStripe.calls if c[0] == "invoice.create") == 1
    setting.last_attempt_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.commit()
    stripe_gateway.maybe_auto_topup(db, signed_up["org"])
    assert sum(1 for c in _DecliningStripe.calls if c[0] == "invoice.create") == 2
    db.close()


def test_payment_failed_webhook_alone_records_the_invoice(signed_up):
    from app import stripe_gateway
    db = _session()
    setting = stripe_gateway.get_auto_topup(db, signed_up["org"])
    failed = {"type": "invoice.payment_failed", "data": {"object": {
        "id": "in_other", "metadata": {"purpose": "wallet_auto_topup",
                                       "organization_id": signed_up["org"], "amount_micro": "20000000"}}}}
    stripe_gateway.handle_event(db, failed)
    db.refresh(setting)
    assert "in_other" in setting.last_error
    db.close()


class _CheckoutCardStripe:
    calls: list = []

    class PaymentIntent:
        @staticmethod
        def retrieve(payment_intent_id):
            return {"id": payment_intent_id, "customer": "cus_checkout", "payment_method": "pm_mastercard"}

    class Customer:
        @staticmethod
        def modify(customer_id, **kw):
            _CheckoutCardStripe.calls.append(("customer.modify", customer_id, kw))


def test_checkout_card_becomes_the_refill_card(signed_up, monkeypatch):
    from app import stripe_gateway
    from app.config import Settings
    from app.models import StripeCustomer
    monkeypatch.setattr(stripe_gateway, "get_settings", lambda: Settings(stripe_secret_key="sk_test_x"))
    monkeypatch.setattr(stripe_gateway, "_stripe", lambda: _CheckoutCardStripe)
    _CheckoutCardStripe.calls.clear()
    db = _session()
    db.add(StripeCustomer(organization_id=signed_up["org"], stripe_customer_id="cus_checkout"))
    setting = stripe_gateway.get_auto_topup(db, signed_up["org"])
    setting.last_error = "American Express ending 1008 was declined by the bank (do_not_honor)."
    db.commit()
    event = _topup_event(signed_up["org"], 50_000_000, payment_intent="pi_mastercard")
    assert stripe_gateway.handle_event(db, event)["outcome"] == "credited"
    assert _CheckoutCardStripe.calls == [
        ("customer.modify", "cus_checkout", {"invoice_settings": {"default_payment_method": "pm_mastercard"}})]
    db.refresh(setting)
    assert setting.last_error is None
    db.close()


def test_refund_debits_wallet(signed_up):
    from app import stripe_gateway
    from app.models import StripeCustomer
    db = _session()
    db.add(StripeCustomer(organization_id=signed_up["org"], stripe_customer_id="cus_test_1"))
    db.commit()
    before = _balance(signed_up)
    event = {
        "type": "charge.refunded",
        "data": {"object": {
            "id": "ch_test_1",
            "customer": "cus_test_1",
            "refunds": {"data": [{"id": "re_test_1", "amount": 500}]},
        }},
    }
    assert stripe_gateway.handle_event(db, event)["outcome"] == "debited"
    assert stripe_gateway.handle_event(db, event)["outcome"] == "duplicate"
    db.close()
    assert float(before) - float(_balance(signed_up)) == 5.0


def test_topup_minimum_enforced(signed_up):
    r = signed_up["client"].post("/v1/wallet/topups/checkout", json={"amount": "5"},
                                 headers=signed_up["headers"])
    assert r.status_code == 400


def test_webhook_rejects_bad_signature(signed_up, monkeypatch):
    from app import stripe_gateway
    from app.config import Settings
    monkeypatch.setattr(stripe_gateway, "get_settings",
                        lambda: Settings(stripe_secret_key="sk_test_x",
                                         stripe_webhook_secret="whsec_test"))
    r = signed_up["client"].post("/v1/webhooks/stripe", content=b"{}",
                                 headers={"stripe-signature": "t=1,v1=bad"})
    assert r.status_code == 400


def test_auto_topup_requires_a_session_and_stripe(signed_up):
    c = signed_up["client"]
    r = c.post("/v1/wallet/auto-topup", json={"enabled": True, "threshold": "10", "amount": "20"},
               headers=signed_up["headers"])
    assert r.status_code == 403 and "session" in r.json()["error"]["message"]
    code = c.post("/v1/auth/request-code", json={"email": "dev@example.com"}).json()["dev_code"]
    token = c.post("/v1/auth/verify-code", json={"email": "dev@example.com", "code": code}).json()["session_token"]
    r = c.post("/v1/wallet/auto-topup", json={"enabled": True, "threshold": "10", "amount": "20"},
               headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403 and "Stripe" in r.json()["error"]["message"]
    r = signed_up["client"].get("/v1/wallet/auto-topup", headers=signed_up["headers"])
    assert r.status_code == 200
    assert r.json()["enabled"] is False









class _AuditStripe:
    deleted: list = []

    class Customer:
        @staticmethod
        def retrieve(cid):
            return {"id": cid, "currency": "eur", "invoice_settings": {"default_payment_method": "pm_1"}}

    class Invoice:
        @staticmethod
        def retrieve(iid):
            return {"id": iid, "status": "paid", "amount_paid": 0, "currency": "eur"}

        @staticmethod
        def list(customer, limit):
            return {"data": [
                {"id": "in_orphan", "status": "draft", "currency": "eur", "amount_due": 0, "created": 0,
                 "metadata": {"purpose": "wallet_auto_topup"}, "lines": {"data": []}},
                {"id": "in_real", "status": "paid", "currency": "usd", "amount_due": 2000, "created": 0,
                 "metadata": {"purpose": "wallet_auto_topup"}, "lines": {"data": [{}]}},
            ]}

        @staticmethod
        def delete(iid):
            _AuditStripe.deleted.append(iid)




def test_attribution_meta_takes_body_then_cookies_and_drops_junk():
    from app import stripe_gateway
    body = {"datafast_visitor_id": "3cff4252-fa96-4gec-8b1b-bs695e763b65", "datafast_session_id": None, "amount": "10"}
    cookies = {"datafast_visitor_id": "from-cookie", "datafast_session_id": "sess_1"}
    assert stripe_gateway.attribution_meta(body, cookies) == {
        "datafast_visitor_id": "3cff4252-fa96-4gec-8b1b-bs695e763b65", "datafast_session_id": "sess_1"}
    assert stripe_gateway.attribution_meta({"datafast_visitor_id": "x" * 65, "datafast_session_id": "a b"}, None) == {}


def test_checkout_attribution_falls_back_to_the_signup_visitor():
    from app import stripe_gateway
    from app.models import Organization
    org = Organization(name="w", first_touch={"datafast_visitor_id": "v_signup", "utm_source": "x"})
    assert stripe_gateway.checkout_attribution(org, {}) == {"datafast_visitor_id": "v_signup"}
    assert stripe_gateway.checkout_attribution(org, None) == {"datafast_visitor_id": "v_signup"}
    sent = {"datafast_visitor_id": "v_now", "datafast_session_id": "s_now"}
    assert stripe_gateway.checkout_attribution(org, sent) == sent
    assert stripe_gateway.checkout_attribution(Organization(name="w"), {}) == {}
    assert stripe_gateway.checkout_attribution(Organization(name="w", first_touch={"datafast_visitor_id": "a b"}), {}) == {}
