
import pytest

from app.adapters import get_adapter, live_capabilities, wired_capabilities
from app.adapters.base import RawProviderResponse
from app.adapters.leadmagic import (CREDITS, CREDIT_USD, ENDPOINTS, PRICING, LeadMagicAdapter,
                                    _enrich_body, _find_body, _verify_body)
from app.adapters.mock import MockAdapter
from app.config import get_settings
from app.errors import ApiError


def _resp(status, body):
    return RawProviderResponse(status_code=status, payload=body, duration_ms=10)


FIND_OK = {"email": "john.doe@company.com", "status": "valid", "credits_consumed": 1,
           "message": "Valid email found.", "first_name": "John", "last_name": "Doe",
           "domain": "company.com", "mx_provider": "Google Workspace", "employment_verified": True,
           "has_mx": True, "company_name": "Company Inc", "company_industry": "Technology",
           "company_size": "51-200", "company_profile_url": "https://example.com/company/acme"}
FIND_MISS = {"email": None, "status": None, "credits_consumed": 0, "message": "No email found."}

VERIFY_OK = {"email": "jane@leadmagic.io", "email_status": "valid", "is_domain_catch_all": False,
             "credits_consumed": 0.25, "message": "Email is valid.", "mx_record": "aspmx.l.google.com",
             "mx_provider": "Google Workspace", "mx_gateway": None, "mx_security_gateway": False,
             "company_name": "Leadmagic", "company_industry": "Internet", "company_size": "11-50",
             "company_founded": 2022, "company_location": {"city": "Austin", "state": "Texas",
                                                            "country": "United States"}}
VERIFY_INVALID = {**VERIFY_OK, "email_status": "invalid", "message": "Mail server rejected."}
VERIFY_UNKNOWN = {"email": "x@y.z", "email_status": "unknown", "credits_consumed": 0,
                  "message": "Could not reach the mail server."}

ENRICH_OK = {"companyName": "Company Inc", "companyId": 12345, "industry": "Technology",
             "employeeCount": 150, "employeeRange": "51-200", "founded": 2015,
             "headquarters": {"city": "San Francisco", "state": "California", "country": "United States"},
             "revenue": "$10M-$50M", "followerCount": 25000,
             "b2b_profile_url": "https://example.com/company/acme", "logo_url": "https://l",
             "description": "Makes things.", "specialties": ["CRM"], "competitors": ["rival.com"],
             "credits_consumed": 1, "message": "Company found."}
ENRICH_MISS = {"credits_consumed": 0, "message": "Company not found."}


def test_registry_defaults_to_mock():
    get_settings.cache_clear()
    assert isinstance(get_adapter("leadmagic", "contact.find"), MockAdapter)


def test_registry_serves_live_leadmagic_when_keyed(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("LEADMAGIC_API_KEY", "lm_test")
    get_settings.cache_clear()
    try:
        assert live_capabilities("leadmagic") == set(ENDPOINTS)
        for cap in ENDPOINTS:
            assert type(get_adapter("leadmagic", cap)).__name__ == "LeadMagicAdapter", cap
    finally:
        get_settings.cache_clear()
    assert wired_capabilities("leadmagic") == {"contact.find", "contact.verify", "company.enrich",
                                               "contact.phone", "company.jobs"}


def test_bodies_clean_inputs():
    assert _find_body({"first_name": " Alex ", "last_name": "Rivera", "company_domain": "https://www.Example.com/about"}) == \
        {"first_name": "Alex", "last_name": "Rivera", "domain": "example.com"}
    assert _verify_body({"email": " Alex@Example.com "}) == {"email": "alex@example.com"}
    assert _enrich_body({"domain": "www.openrouter.ai"}) == {"company_domain": "openrouter.ai"}




def test_classify_transport_and_provider_errors():
    a = LeadMagicAdapter(1)
    assert a.classify("contact.find", _resp(408, {})).kind == "provider_timeout"
    assert a.classify("contact.find", _resp(429, {})).kind == "provider_rate_limited"
    assert "credentials" in a.classify("contact.find", _resp(401, {"message": "bad key"})).detail
    assert "credits" in a.classify("contact.find", _resp(402, {"message": "no credits"})).detail
    assert a.classify("contact.find", _resp(422, {"message": "domain required"})).kind == "provider_error"
    assert a.classify("contact.find", _resp(404, {"message": "not found"})).kind == "no_match"
    for o in (a.classify("contact.find", _resp(500, {})), a.classify("contact.find", _resp(404, {}))):
        assert not o.billable


def test_classify_outcomes_follow_provider_charging():
    a = LeadMagicAdapter(1)
    assert a.classify("contact.find", _resp(200, FIND_OK)).billable
    miss = a.classify("contact.find", _resp(200, FIND_MISS))
    assert miss.kind == "no_match" and not miss.billable
    assert a.classify("contact.verify", _resp(200, VERIFY_OK)).kind == "succeeded"
    assert a.classify("contact.verify", _resp(200, VERIFY_INVALID)).kind == "succeeded"
    unknown = a.classify("contact.verify", _resp(200, VERIFY_UNKNOWN))
    assert unknown.kind == "no_match" and not unknown.billable
    assert a.classify("company.enrich", _resp(200, ENRICH_OK)).billable
    assert a.classify("company.enrich", _resp(200, ENRICH_MISS)).kind == "no_match"


def test_normalize_find():
    out = LeadMagicAdapter(1).normalize("contact.find", _resp(200, FIND_OK))
    assert out["email"] == "john.doe@company.com" and out["status"] == "valid"
    assert out["employment_verified"] is True and out["mx_provider"] == "Google Workspace"
    assert out["person"] == {"first_name": "John", "last_name": "Doe"}
    assert out["company"]["domain"] == "company.com" and out["company"]["size"] == "51-200"
    assert "confidence" not in out


def test_normalize_verify():
    out = LeadMagicAdapter(1).normalize("contact.verify", _resp(200, VERIFY_INVALID))
    assert out["status"] == "invalid" and out["catch_all"] is False
    assert out["mx_record"] == "aspmx.l.google.com"
    assert out["company"]["founded"] == 2022 and out["company"]["location"]["city"] == "Austin"


def test_normalize_enrich():
    out = LeadMagicAdapter(1).normalize("company.enrich", _resp(200, ENRICH_OK))
    assert out["company"]["name"] == "Company Inc" and out["company"]["id"] == 12345
    assert out["employee_range"] == "51-200" and out["employee_count"] == 150 and out["founded"] == 2015
    assert out["location"] == {"city": "San Francisco", "state": "California", "country": "United States"}
    assert out["revenue"] == "$10M-$50M" and out["competitors"] == ["rival.com"]


