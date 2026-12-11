
import importlib

import pytest

from app.adapters.base import RawProviderResponse
from app.adapters.findymail import CREDIT_USD, PHONE_CREDITS, PRICING, VERIFY_USD, FindymailAdapter, _body
from app.catalog.endpoint_manifests import MANIFESTS
from app.config import get_settings
from app.errors import ApiError


def _resp(status, body):
    return RawProviderResponse(status_code=status, payload=body, duration_ms=10)


FIND = {"first_name": " Jane ", "last_name": "Doe", "company_domain": "https://www.Globex.com/team"}


def test_bodies():
    assert _body("contact.find", FIND) == {"name": "Jane Doe", "domain": "globex.com"}
    assert _body("contact.verify", {"email": " A@Globex.com "}) == {"email": "a@globex.com"}
    assert _body("contact.phone", {"profile_url": "https://www.linkedin.com/in/x"}) == {"linkedin_url": "https://www.linkedin.com/in/x"}


def test_phone_without_a_linkedin_profile_is_another_providers():
    a = FindymailAdapter(0)
    with pytest.raises(ApiError) as e:
        a.validate_input("contact.phone", {"email": "a@globex.com"})
    assert e.value.code == "provider_not_available"
    assert a.validate_input("contact.phone", {"profile_url": "https://www.linkedin.com/in/x"})
    with pytest.raises(ApiError) as e:
        a.validate_input("company.enrich", {"domain": "globex.com"})
    assert e.value.code == "provider_not_available"


def test_find_bills_a_verified_email_and_a_miss_costs_nothing():
    a = FindymailAdapter(0)
    hit = _resp(200, {"contact": {"name": "Jane Doe", "domain": "globex.com", "email": "Jane@globex.com"}})
    assert a.classify("contact.find", hit).kind == "succeeded" and a.classify("contact.find", hit).billable
    assert a.cost("contact.find", FIND, hit) == (round(CREDIT_USD * 1_000_000), "estimated")
    out = a.normalize("contact.find", hit)
    assert out["email"] == "jane@globex.com" and out["status"] == "valid"
    assert out["person"] == {"first_name": "Jane", "last_name": "Doe", "position": ""}
    for miss in (_resp(200, {"contact": None}), _resp(200, {}), _resp(404, {"error": "not found"})):
        o = a.classify("contact.find", miss)
        assert o.kind == "no_match" and o.billable is False
        assert a.cost("contact.find", FIND, miss) == (0, "estimated")


def test_verify_never_calls_an_address_invalid():
    a = FindymailAdapter(0)
    ok = _resp(200, {"email": "a@globex.com", "verified": True, "provider": "Google"})
    assert a.classify("contact.verify", ok).kind == "succeeded"
    assert a.normalize("contact.verify", ok) == {"email": "a@globex.com", "status": "valid",
                                                 "provider_status": "verified", "mail_provider": "Google"}
    unsure = _resp(200, {"email": "x@ssci.senate.gov", "verified": False, "provider": None})
    o = a.classify("contact.verify", unsure)
    assert o.kind == "no_match" and o.billable is False
    assert a.normalize("contact.verify", unsure)["status"] == "unknown"


def test_phone_costs_ten_credits_only_when_found():
    a = FindymailAdapter(0)
    hit = _resp(200, {"phone": "+15717485010", "line_type": "Mobile"})
    assert a.classify("contact.phone", hit).kind == "succeeded"
    assert a.cost("contact.phone", {}, hit) == (round(PHONE_CREDITS * CREDIT_USD * 1_000_000), "estimated")
    assert a.normalize("contact.phone", hit) == {"phone": "+15717485010", "type": "mobile"}
    miss = _resp(200, {"phone": None, "line_type": None})
    assert a.classify("contact.phone", miss).kind == "no_match" and a.cost("contact.phone", {}, miss) == (0, "estimated")


def test_account_problems_are_provider_errors_not_misses():
    a = FindymailAdapter(0)
    for code, word in ((402, "credits"), (423, "paused"), (401, "credentials")):
        o = a.classify("contact.find", _resp(code, {"error": "x"}))
        assert o.kind == "provider_error" and word in o.detail and o.billable is False
    assert a.classify("contact.find", _resp(429, {})).kind == "provider_rate_limited"
    assert a.classify("contact.find", _resp(408, {})).kind == "provider_timeout"




def test_raw_endpoints_use_the_bearer_token(monkeypatch):
    endpoint_mod = importlib.import_module("app.adapters.endpoint")
    monkeypatch.setattr(endpoint_mod.get_settings(), "findymail_api_key", "tok", raising=False)
    assert endpoint_mod._auth("findymail") == {"headers": {"Authorization": "Bearer tok"}}
    paths = {e["endpoint"] for e in MANIFESTS["findymail"]}
    assert {"/api/search/name", "/api/search/business-profile", "/api/search/employees", "/api/search/phone",
            "/api/verify", "/api/search/reverse-email", "/api/search/company"} == paths


RAW_FINDER_CREDITS = {"/api/search/name": 1, "/api/search/business-profile": 1, "/api/search/company": 1,
                      "/api/search/employees": 5, "/api/search/reverse-email": 2, "/api/search/phone": PHONE_CREDITS}


