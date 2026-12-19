
import pytest

from app.adapters import get_adapter, live_capabilities, wired_capabilities
from app.adapters.apollo import (CREDIT_USD, ENDPOINTS, PRICING, ApolloAdapter, _body, _employee_range)
from app.adapters.base import RawProviderResponse
from app.adapters.mock import MockAdapter
from app.config import get_settings
from app.errors import ApiError

pytestmark = pytest.mark.usefixtures("reference_rate")


def _resp(status, body):
    return RawProviderResponse(status_code=status, payload=body, duration_ms=10)


ORG = {"id": "5e66b6381e05b4008c8331b8", "name": "Company Inc", "website_url": "http://www.company.com",
       "primary_domain": "company.com", "industry": "information technology & services",
       "estimated_num_employees": 150, "founded_year": 2015, "city": "San Francisco", "state": "California",
       "country": "United States", "linkedin_url": "http://www.linkedin.com/company/company-inc",
       "logo_url": "https://l", "short_description": "Makes things.", "annual_revenue_printed": "12M",
       "total_funding_printed": "40M", "latest_funding_stage": "Series B",
       "technology_names": ["Salesforce", "Gmail"], "keywords": ["crm", "saas"],
       "organization_headcount_six_month_growth": 0.12}
PERSON_OK = {"id": "66e0c3a1", "first_name": "John", "last_name": "Doe", "name": "John Doe",
             "title": "Head of Sales", "headline": "Head of Sales at Company Inc", "seniority": "head",
             "departments": ["master_sales"], "email": "john.doe@company.com", "email_status": "verified",
             "linkedin_url": "http://www.linkedin.com/in/johndoe", "photo_url": "https://p",
             "city": "Paris", "state": None, "country": "France", "match_confidence": "high",
             "organization_name": "Company Inc", "organization": ORG,
             "employment_history": [{"title": "Head of Sales", "organization_name": "Company Inc",
                                     "start_date": "2022-01-01", "end_date": None, "current": True},
                                    {"title": "AE", "organization_name": "Old Co", "start_date": "2018-01-01",
                                     "end_date": "2021-12-01", "current": False}]}
PERSON_NO_EMAIL = {**PERSON_OK, "email": "email_not_unlocked@domain.com", "email_status": "unavailable"}
PERSON_MISS = {"person": None}


def test_registry_defaults_to_mock():
    get_settings.cache_clear()
    assert isinstance(get_adapter("apollo", "contact.find"), MockAdapter)


def test_registry_serves_live_apollo_when_keyed(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("APOLLO_API_KEY", "ap_test")
    get_settings.cache_clear()
    try:
        assert live_capabilities("apollo") == set(ENDPOINTS)
        for cap in ENDPOINTS:
            assert type(get_adapter("apollo", cap)).__name__ == "ApolloAdapter", cap
    finally:
        get_settings.cache_clear()
    assert wired_capabilities("apollo") == {"contact.find", "person.enrich", "company.enrich", "company.funding",
                                            "company.search", "people.search", "contact.phone"}


def test_bodies_clean_inputs():
    assert _body("contact.find", {"first_name": " Alex ", "last_name": "Rivera", "company_domain": "https://www.Example.com/about"}) == \
        {"first_name": "Alex", "last_name": "Rivera", "domain": "example.com",
         "reveal_personal_emails": False, "reveal_phone_number": False}
    assert _body("person.enrich", {"email": " Alex@Example.com "})["email"] == "alex@example.com"
    assert _body("person.enrich", {"profile_url": "https://www.linkedin.com/in/alex"})["linkedin_url"] == "https://www.linkedin.com/in/alex"
    assert "reveal_phone_number" in _body("person.enrich", {"email": "a@b.c"})
    assert _body("company.enrich", {"domain": "@www.openrouter.ai"}) == {"domain": "openrouter.ai"}
    assert _employee_range(150) == "51-200" and _employee_range(20000) == "10001+" and _employee_range(None) == ""




def test_classify_transport_and_provider_errors():
    a = ApolloAdapter(1)
    assert a.classify("contact.find", _resp(408, {})).kind == "provider_timeout"
    assert a.classify("contact.find", _resp(429, {"error": "rate limit"})).kind == "provider_rate_limited"
    assert "credentials" in a.classify("contact.find", _resp(401, {"error": "Invalid API key"})).detail
    assert "credits" in a.classify("contact.find", _resp(403, {"error": "Insufficient credits"})).detail
    assert "credits" in a.classify("contact.find", _resp(402, {})).detail
    assert a.classify("contact.find", _resp(422, {"error": "domain is required"})).kind == "provider_error"
    assert a.classify("contact.find", _resp(404, {})).kind == "no_match"
    for o in (a.classify("contact.find", _resp(500, {})), a.classify("contact.find", _resp(404, {}))):
        assert not o.billable
        assert a.cost("contact.find", {}, _resp(500, {})) == (0, "estimated")


def test_classify_and_cost_follow_provider_charging():
    a = ApolloAdapter(1)
    credit = round(CREDIT_USD * 1_000_000)
    ok = a.classify("contact.find", _resp(200, {"person": PERSON_OK}))
    assert ok.kind == "succeeded" and ok.billable
    assert a.cost("contact.find", {}, _resp(200, {"person": PERSON_OK})) == (credit, "estimated")
    locked = a.classify("contact.find", _resp(200, {"person": PERSON_NO_EMAIL}))
    assert locked.kind == "no_match" and not locked.billable
    assert a.cost("contact.find", {}, _resp(200, {"person": PERSON_NO_EMAIL})) == (credit, "estimated")
    miss = a.classify("contact.find", _resp(200, PERSON_MISS))
    assert miss.kind == "no_match" and not miss.billable
    assert a.cost("contact.find", {}, _resp(200, PERSON_MISS)) == (0, "estimated")
    assert a.classify("person.enrich", _resp(200, {"person": PERSON_NO_EMAIL})).billable
    assert a.classify("person.enrich", _resp(200, {"person": {**PERSON_OK, "match_confidence": "none"}})).kind == "no_match"
    assert a.classify("company.enrich", _resp(200, {"organization": ORG})).billable
    assert a.cost("company.enrich", {}, _resp(200, {"organization": ORG})) == (credit, "estimated")
    assert a.classify("company.enrich", _resp(200, {"organization": None})).kind == "no_match"
    assert a.cost("company.enrich", {}, _resp(200, {"organization": None})) == (0, "estimated")


def test_find_at_another_company_is_a_free_miss():
    a = ApolloAdapter(1)
    credit = round(CREDIT_USD * 1_000_000)
    elsewhere = _resp(200, {"person": PERSON_OK, "_asked_domain": "example-advisors.com"})
    out = a.classify("contact.find", elsewhere)
    assert out.kind == "no_match" and not out.billable
    assert out.detail == "apollo matched the name at company.com, not example-advisors.com"
    assert a.cost("contact.find", {}, elsewhere) == (credit, "estimated")
    for asked in ("company.com", "eu.company.com"):
        assert a.classify("contact.find", _resp(200, {"person": PERSON_OK, "_asked_domain": asked})).kind == "succeeded"
    sub = {**PERSON_OK, "email": "john@us.company.com"}
    assert a.classify("contact.find", _resp(200, {"person": sub, "_asked_domain": "company.com"})).kind == "succeeded"


def test_normalize_find():
    out = ApolloAdapter(1).normalize("contact.find", _resp(200, {"person": PERSON_OK}))
    assert out["email"] == "john.doe@company.com" and out["status"] == "valid" and out["provider_status"] == "verified"
    assert out["person"]["first_name"] == "John" and out["person"]["position"] == "Head of Sales"
    assert out["person"]["location"] == "Paris, France"
    assert out["company"] == {"name": "Company Inc", "domain": "company.com", "industry": "information technology & services",
                              "size": "51-200", "profile_url": "http://www.linkedin.com/company/company-inc"}
    locked = ApolloAdapter(1).normalize("contact.find", _resp(200, {"person": PERSON_NO_EMAIL}))
    assert locked["email"] == "" and locked["status"] == "invalid"
    blank = ApolloAdapter(1).normalize("contact.find", _resp(200, {"person": {**PERSON_OK, "email_status": None}}))
    assert blank["status"] == "unknown" and blank["provider_status"] == ""


def test_normalize_person():
    out = ApolloAdapter(1).normalize("person.enrich", _resp(200, {"person": PERSON_OK}))
    assert out["person"]["full_name"] == "John Doe" and out["person"]["seniority"] == "head"
    assert out["person"]["linkedin_url"] == "http://www.linkedin.com/in/johndoe"
    assert out["role_history"][0] == {"title": "Head of Sales", "company": "Company Inc", "start_date": "2022-01-01",
                                      "end_date": "", "current": True}
    assert out["role_history"][1]["current"] is False
    assert out["company"]["domain"] == "company.com" and out["company"]["employee_count"] == 150


def test_normalize_enrich():
    out = ApolloAdapter(1).normalize("company.enrich", _resp(200, {"organization": ORG}))
    assert out["company"]["name"] == "Company Inc" and out["company"]["id"] == "5e66b6381e05b4008c8331b8"
    assert out["company"]["profile_url"].endswith("/company/company-inc") and out["company"]["website"] == "http://www.company.com"
    assert out["employee_range"] == "51-200" and out["employee_count"] == 150 and out["founded"] == 2015
    assert out["location"] == {"city": "San Francisco", "state": "California", "country": "United States"}
    assert out["revenue"] == "12M" and out["funding"] == "40M (Series B)"
    assert out["technologies"] == ["Salesforce", "Gmail"] and out["headcount_growth"]["6m"] == 0.12



def _people(limit=4, **kw):
    return {"company_domains": ["https://www.Galois.com/about"], "titles": ["CEO", "Founder"], "limit": limit, **kw}


def test_people_search_needs_a_company_and_a_short_list():
    a = ApolloAdapter(0)
    bad = ({"titles": ["CEO"], "limit": 4},
           {"companies": ["https://www.linkedin.com/company/galois/"], "limit": 4},
           {"companies": ["A", "B", "C", "D"], "limit": 4},
           _people(limit=26))
    for payload in bad:
        with pytest.raises(ApiError) as e:
            a.validate_input("people.search", payload)
        assert e.value.code == "provider_not_available"
    assert a.validate_input("people.search", _people())
    assert a.validate_input("people.search", {"companies": ["GLOBEX, INC"], "titles": ["CEO"], "limit": 4})


def test_company_names_are_compared_without_their_legal_form():
    from app.adapters.apollo import _company_key, _single_company
    assert _company_key("GALOIS, INC.") == _company_key("Galois") == "galois"
    assert _company_key("INDIANA TOOL & MFG. CO., INC.") == "indiana tool and mfg"
    assert _company_key("Physical Optics Corporation (POC)") == "physical optics"
    assert _company_key("Galois Labs") != _company_key("Galois") and _company_key("Co") == "co"
    rows = lambda *names: [{"organization": {"name": n}} for n in names]
    assert _single_company("GALOIS, INC.", rows("Galois Labs", "GALOIS Inc.", "Galois, Inc.", "Colégio Galois")) is None
    assert _single_company("Globex", rows("Globex", "Globex", "Globexm Town Council")) == "Globex"
    assert _single_company("Nobody Home LLC", rows("Globex")) is None


def _fake_apollo(monkeypatch, by_name, reveal):
    import app.adapters.apollo as mod
    calls = []

    class R:
        def __init__(self, body):
            self.status_code, self._b, self.text, self.content = 200, body, "", b"{}"

        def json(self):
            return self._b

    def post(url, json=None, headers=None, timeout=None):
        calls.append((url.rsplit("/", 1)[-1], json))
        if url.endswith("bulk_match"):
            return R({"matches": [reveal[d["id"]] for d in json["details"]], "credits_consumed": len(json["details"])})
        return R({"total_entries": 0, "people": by_name.get(json.get("q_organization_name"), [])})
    monkeypatch.setattr(mod.httpx, "post", post)
    return calls


def test_a_unique_company_name_is_searched_and_only_its_people_are_revealed(monkeypatch):
    row = lambda i, title, org: {"id": i, "title": title, "organization": {"name": org}}
    calls = _fake_apollo(monkeypatch, {"globex": [row("1", "Chief Executive Officer", "Globex"),
                                                  row("2", "Chief Executive", "Globexm Town Council"),
                                                  row("3", "VP of Sales", "Globex")]},
                         {"1": PERSON_OK})
    a = ApolloAdapter(0)
    resp = a.execute("people.search", {"companies": ["GLOBEX, INC"], "titles": ["CEO"], "limit": 4}, None)
    assert [c[0] for c in calls] == ["api_search", "api_search", "bulk_match"]
    assert calls[0][1]["q_organization_name"] == "globex" and "person_titles" not in calls[0][1]
    assert calls[2][1]["details"] == [{"id": "1"}]
    assert a.classify("people.search", resp).kind == "succeeded" and len(a.normalize("people.search", resp)["people"]) == 1


def test_an_ambiguous_company_name_reveals_nobody(monkeypatch):
    row = lambda i, title, org: {"id": i, "title": title, "organization": {"name": org}}
    calls = _fake_apollo(monkeypatch, {"galois": [row("1", "CEO", "GALOIS Inc."), row("2", "CFO", "Galois, Inc.")]}, {})
    a = ApolloAdapter(0)
    resp = a.execute("people.search", {"companies": ["GALOIS, INC."], "titles": ["CEO"], "limit": 4}, None)
    assert [c[0] for c in calls] == ["api_search"]
    assert resp.payload["names_not_unique"] == ["GALOIS, INC."]
    assert a.classify("people.search", resp).kind == "no_match" and a.cost("people.search", {}, resp) == (0, "estimated")


def test_people_search_body_and_quote():
    from app.adapters.apollo import _search_body
    body = _search_body(_people(seniority=["cxo", "owner"], company_headcount=["11-50", "10001+"],
                                locations=["United States"], query="formal methods"))
    assert body["q_organization_domains_list"] == ["galois.com"]
    assert body["person_titles"] == ["CEO", "Founder"] and body["include_similar_titles"] is True
    assert body["person_seniorities"] == ["c_suite", "owner", "founder"]
    assert body["organization_num_employees_ranges"] == ["11,50", "10001,1000000"]
    assert body["person_locations"] == ["United States"] and body["q_keywords"] == "formal methods"
    a = ApolloAdapter(0)
    assert a.quote("people.search", _people(limit=4)).price_micro == 4 * PRICING["people.search"]["per_result"]


def test_people_search_reveals_only_rows_whose_title_was_asked():
    from app.adapters.apollo import _keep_rows
    rows = [{"id": "1", "title": "VP of Software"}, {"id": "2", "title": "Chief Executive Officer & Co-Founder"},
            {"id": "3", "title": "Founder"}, {"id": "4", "title": "Procurement Officer"}, {"title": "CEO"},
            {"id": "6", "title": "CEO"}]
    assert [r["id"] for r in _keep_rows(_people(limit=4), rows)] == ["2", "3", "6"]
    assert [r["id"] for r in _keep_rows(_people(limit=2), rows)] == ["2", "3"]
    assert len(_keep_rows({"company_domains": ["x.com"], "limit": 3}, rows)) == 3
    asked = {"company_domains": ["x.com"], "limit": 10,
             "titles": ["CEO", "CTO", "Founder", "Chief Scientist", "Principal Investigator", "President"]}
    live = ["VP of Engineering", "Senior Vice President/Revenue", "Vice President Program Management", "VP",
            "Chief Executive Officer", "Founder / Blockchain Infrastructure", "Chief Technology Officer",
            "President & CEO", "Co-Founder", "Cofounder and Chief Scientist", "Director of Engineering"]
    kept = [r["title"] for r in _keep_rows(asked, [{"id": str(i), "title": x} for i, x in enumerate(live)])]
    assert kept == ["Chief Executive Officer", "Founder / Blockchain Infrastructure", "Chief Technology Officer",
                    "President & CEO", "Co-Founder", "Cofounder and Chief Scientist"]


def test_people_search_outcome_cost_price_and_rows():
    a = ApolloAdapter(0)
    hit = _resp(200, {"search_total": 9, "kept": 2, "credits_consumed": 0,
                      "matches": [PERSON_OK, {"match_confidence": "none"}, PERSON_NO_EMAIL]})
    assert a.classify("people.search", hit).kind == "succeeded"
    assert a.cost("people.search", _people(), hit) == (round(2 * CREDIT_USD * 1_000_000), "estimated")
    assert a.delivered_price_micro("people.search", _people(), hit) == 2 * PRICING["people.search"]["per_result"]
    people = a.normalize("people.search", hit)["people"]
    assert [p["email"] for p in people] == ["john.doe@company.com", ""]
    assert people[0]["current_title"] == "Head of Sales" and people[0]["company_domain"] == "company.com"
    assert people[0]["email_status"] == "valid" and people[1]["email_status"] == ""
    miss = _resp(200, {"search_total": 0, "kept": 0, "credits_consumed": 0, "matches": []})
    assert a.classify("people.search", miss).kind == "no_match" and a.classify("people.search", miss).billable is False
    assert a.cost("people.search", _people(), miss) == (0, "estimated")
    assert a.delivered_price_micro("contact.find", {}, hit) is None



FUNDED = {**ORG, "total_funding": 94249996, "latest_funding_stage": "Other", "annual_revenue": 3400000,
          "latest_funding_round_date": "2026-04-01T00:00:00.000+00:00",
          "primary_phone": {"sanitized_number": "+15717485010"}, "naics_codes": ["513210", "541512"], "sic_codes": ["7375"],
          "departmental_head_count": {"engineering": 14, "sales": 5, "legal": 0},
          "funding_events": [
              {"date": "2022-04-01T00:00:00.000+00:00", "type": "Series A", "amount": "12M", "currency": "$",
               "investors": "Razor's Edge Ventures, TenEleven Ventures", "news_url": "https://venturebeat.com/x"},
              {"date": "2026-04-01T00:00:00.000+00:00", "type": "Other", "amount": "50M", "currency": "$",
               "investors": "US Defense Logistics Agency", "news_url": "https://www.prnewswire.com/y"},
              {"date": "2021-07-01T00:00:00.000+00:00", "type": "Other", "currency": "$", "news_url": None,
               "investors": "National Science Foundation (NSF) Small Business Innovation Research (SBIR)"}]}


def test_company_funding_reads_the_rounds_newest_first():
    a = ApolloAdapter(0)
    resp = _resp(200, {"organization": FUNDED})
    assert a.classify("company.funding", resp).kind == "succeeded"
    assert a.cost("company.funding", {"domain": "globex.com"}, resp) == (round(CREDIT_USD * 1_000_000), "estimated")
    out = a.normalize("company.funding", resp)
    assert out["total_funding"] == 94249996.0 and out["revenue"] == 3400000.0
    assert [r["date"] for r in out["funding_rounds"]] == ["2026-04-01", "2022-04-01", "2021-07-01"]
    assert out["latest_round"] == {"type": "Other", "amount": 50_000_000.0, "date": "2026-04-01"}
    assert out["funding_rounds"][1]["investors"] == ["Razor's Edge Ventures", "TenEleven Ventures"]
    assert out["funding_rounds"][2]["amount"] is None and out["funding_rounds"][0]["news_url"].startswith("https://www.prnewswire")
    assert "US Defense Logistics Agency" in out["investors"]
    assert PRICING["company.funding"]["base"] == PRICING["company.enrich"]["base"]


def test_company_funding_misses_when_nothing_is_on_file():
    a = ApolloAdapter(0)
    bare = _resp(200, {"organization": {**ORG, "total_funding_printed": None, "latest_funding_stage": None}})
    assert a.classify("company.funding", bare).kind == "no_match" and a.classify("company.funding", bare).billable is False
    assert a.classify("company.funding", _resp(200, {"organization": None})).kind == "no_match"


def test_company_enrich_surfaces_what_the_record_already_carries():
    out = ApolloAdapter(0).normalize("company.enrich", _resp(200, {"organization": FUNDED}))
    assert out["phone"] == "+15717485010" and out["naics_codes"] == ["513210", "541512"]
    assert out["departments"] == {"engineering": 14, "sales": 5}
    assert len(out["funding_rounds"]) == 3 and out["funding_rounds"][0]["type"] == "Other"



def test_company_search_body_outcome_and_rows():
    a = ApolloAdapter(0)
    assert _body("company.search", {"query": " Galois ", "location": "United States", "limit": 3}) == {
        "q_organization_name": "Galois", "organization_locations": ["United States"], "page": 1, "per_page": 3}
    assert _body("company.search", {"query": "Galois", "limit": 500})["per_page"] == 100
    filtered = _body("company.search", {"query": "fintech", "location": "Berlin", "headcount": ["51-200", "10001+", "nope"],
                                        "industries": [" Financial Services ", ""]})
    assert filtered["organization_num_employees_ranges"] == ["51,200", "10001,1000000"]
    assert filtered["q_organization_keyword_tags"] == ["Financial Services"]
    hit = _resp(200, {"organizations": [ORG, {"id": "x", "name": "Galois Labs", "website_url": "https://www.galoislabs.io/"}],
                      "accounts": [], "pagination": {"total_entries": 2}})
    assert a.classify("company.search", hit).kind == "succeeded"
    assert a.cost("company.search", {}, hit) == (round(CREDIT_USD * 1_000_000), "estimated")
    rows = a.normalize("company.search", hit)["companies"]
    assert rows[0]["domain"] == "company.com" and rows[0]["linkedin_url"] == "http://www.linkedin.com/company/company-inc"
    assert rows[0]["universal_name"] == "company-inc" and rows[0]["employee_range"] == "51-200" and rows[0]["founded"] == 2015
    assert rows[1]["domain"] == "galoislabs.io" and rows[1]["industry"] == ""
    miss = _resp(200, {"organizations": [], "accounts": []})
    assert a.classify("company.search", miss).kind == "no_match" and a.cost("company.search", {}, miss) == (0, "estimated")
    assert a.quote("company.search", {"query": "Galois", "limit": 50}).price_micro == PRICING["company.search"]["base"]



def test_preview_shows_who_is_there_and_reveals_nobody(monkeypatch):
    row = lambda i, first, masked, title, email=True: {"id": i, "first_name": first, "last_name_obfuscated": masked,
                                                       "title": title, "has_email": email, "organization": {"name": "Globex"}}
    calls = _fake_apollo(monkeypatch, {"globex": [row("1", "Jane", "Iy***r", "Chief Executive Officer"),
                                                  row("2", "David", "Ma***y", "Chief Technology Officer", email=False),
                                                  row("3", "Pat", "Sm***h", "VP of Sales")]}, {})
    a = ApolloAdapter(0)
    payload = {"companies": ["GLOBEX, INC"], "titles": ["CEO", "CTO"], "limit": 4, "detail": "short"}
    from app.adapters.apollo import PREVIEW_PRICE
    assert a.quote("people.search", payload).price_micro == PREVIEW_PRICE
    resp = a.execute("people.search", a.validate_input("people.search", payload), None)
    assert [c[0] for c in calls] == ["api_search", "api_search"]
    assert a.classify("people.search", resp).kind == "succeeded" and a.cost("people.search", payload, resp) == (0, "estimated")
    assert a.delivered_price_micro("people.search", payload, resp) is None
    out = a.normalize("people.search", resp)
    assert out["preview"] is True and "person_ids" in out["note"]
    assert out["people"] == [
        {"person_id": "1", "name": "Jane Iy***r", "first_name": "Jane", "last_name_masked": "Iy***r",
         "current_title": "Chief Executive Officer", "current_company": "Globex", "company_domain": "", "has_email": True, "linkedin_url": "", "email": ""},
        {"person_id": "2", "name": "David Ma***y", "first_name": "David", "last_name_masked": "Ma***y",
         "current_title": "Chief Technology Officer", "current_company": "Globex", "company_domain": "", "has_email": False, "linkedin_url": "", "email": ""}]


def test_a_one_domain_preview_carries_the_domain_the_caller_asked(monkeypatch):
    row = lambda i: {"id": i, "first_name": "Ada", "last_name_obfuscated": "Lo***e", "title": "Founder",
                     "has_email": True, "organization": {"name": "Modern Inbound"}}
    a = ApolloAdapter(0)
    _fake_apollo(monkeypatch, {None: [row("1")]}, {})
    one = a.execute("people.search", {"company_domains": ["https://www.ModernInbound.com/"], "detail": "short"}, None)
    assert [p["company_domain"] for p in a.normalize("people.search", one)["people"]] == ["moderninbound.com"]
    _fake_apollo(monkeypatch, {None: [row("1")]}, {})
    two = a.execute("people.search", {"company_domains": ["a.com", "b.com"], "detail": "short"}, None)
    assert [p["company_domain"] for p in a.normalize("people.search", two)["people"]] == [""]


def test_person_ids_reveal_exactly_the_people_picked(monkeypatch):
    calls = _fake_apollo(monkeypatch, {}, {"1": PERSON_OK})
    a = ApolloAdapter(0)
    payload = a.validate_input("people.search", {"person_ids": ["1"]})
    assert a.quote("people.search", payload).price_micro == PRICING["people.search"]["per_result"]
    resp = a.execute("people.search", payload, None)
    assert [c[0] for c in calls] == ["bulk_match"] and calls[0][1]["details"] == [{"id": "1"}]
    assert a.classify("people.search", resp).kind == "succeeded"
    assert a.normalize("people.search", resp)["people"][0]["email"] == "john.doe@company.com"
    assert a.delivered_price_micro("people.search", payload, resp) == PRICING["people.search"]["per_result"]
    with pytest.raises(ApiError) as e:
        a.validate_input("people.search", {"person_ids": [str(i) for i in range(26)]})
    assert e.value.code == "invalid_request"


def test_the_linkedin_route_never_runs_a_search_for_person_ids():
    from app.adapters.apify import ApifyAdapter
    try:
        ApifyAdapter(0).validate_input("people.search", {"person_ids": ["1"]})
    except Exception as e:
        assert getattr(e, "code", None) == "provider_not_available"
    else:
        raise AssertionError("the LinkedIn route accepted person_ids")


def test_the_linkedin_route_never_answers_a_domain_only_search_with_every_company():
    from app.adapters.apify import ApifyAdapter
    a = ApifyAdapter(0)
    from app.adapters.apify_people import targets
    payload = a.validate_input("people.search", {"company_domains": ["dovermicrosystems.com"], "titles": ["CEO"], "limit": 4})
    assert targets(payload) == [{"name": "", "domain": "dovermicrosystems.com"}]
    ok = a.validate_input("people.search", {"company_domains": ["galois.com"], "companies": ["Galois, Inc."], "titles": ["CEO"], "limit": 4})
    assert ok["companies"] == ["Galois, Inc."]


def _fake_phone(monkeypatch, match: dict, polls: list):
    import app.adapters.apollo as ap
    calls, waits, left = [], [], list(polls)

    class R:
        def __init__(self, code, body): self.status_code, self._b, self.content, self.text = code, body, b"x", ""
        def json(self): return self._b

    def post(url, json=None, **kw):
        calls.append(("match", url, json))
        return R(200, match)

    def get(url, **kw):
        calls.append(("poll", url, None))
        return R(*left.pop(0))
    monkeypatch.setattr(ap.httpx, "post", post)
    monkeypatch.setattr(ap.httpx, "get", get)
    monkeypatch.setattr(ap.time, "sleep", waits.append)
    return calls, waits


PENDING = (404, {"error_code": "result_pending", "retry_after_seconds": 10})


def _reveal(numbers, credits=8):
    return (200, {"request_id": -513, "webhook_status": "failed", "request_type": "phone", "last_dispatched_at": None,
                  "failure_reason": "Webhook URL is missing",
                  "webhook_result": {"status": "success", "credits_consumed": credits,
                                     "people": [{"id": "66e0c3a1", "status": "success", "phone_numbers": numbers}]}})


def _number(number, type_cd, **kw):
    return {"sanitized_number": number, "raw_number": number, "type_cd": type_cd, "status_cd": "valid_number",
            "confidence_cd": "high", "dnc_status_cd": "not_found", **kw}




def test_contact_phone_misses_are_free_and_a_slow_reveal_moves_on(monkeypatch):
    credit = round(CREDIT_USD * 1_000_000)
    a = ApolloAdapter(0)
    by_email = a.validate_input("contact.phone", {"email": " John.Doe@Company.com "})
    calls, _ = _fake_phone(monkeypatch, PERSON_MISS, [])
    resp = a.execute("contact.phone", by_email, None)
    assert calls[0][2]["email"] == "john.doe@company.com" and len(calls) == 1
    assert a.classify("contact.phone", resp).kind == "no_match" and a.cost("contact.phone", by_email, resp) == (0, "estimated")
    for numbers in ([], [_number("+33100000000", "work_hq")]):
        _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 7}, [_reveal(numbers, credits=0)])
        resp = a.execute("contact.phone", by_email, None)
        o = a.classify("contact.phone", resp)
        assert o.kind == "no_match" and not o.billable and a.cost("contact.phone", by_email, resp) == (credit, "estimated")
        assert a.normalize("contact.phone", resp)["phone"] == ""
    calls, waits = _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 7}, [PENDING] * 7)
    resp = a.execute("contact.phone", by_email, None)
    assert resp.status_code == 408 and sum(waits) == 60 and len(calls) == 8
    assert a.classify("contact.phone", resp).kind == "provider_timeout"
    assert a.cost("contact.phone", by_email, resp) == (credit, "estimated")
    _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 7}, [(200, {"webhook_status": "failed", "webhook_result": {"status": "failed", "people": []}})])
    assert a.classify("contact.phone", a.execute("contact.phone", by_email, None)).kind == "provider_error"


class _FakeResources:
    def __init__(self): self.rows = {}
    def get(self, kind, name):
        return self.rows.get((kind, name))
    def put(self, kind, name, external_id, meta=None):
        self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def delete(self, kind, name):
        return self.rows.pop((kind, name), None) is not None


def test_contact_phone_keeps_a_slow_reveal_and_reads_it_on_retry(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.adapters.apollo import PHONE_PENDING_KIND
    credit = round(CREDIT_USD * 1_000_000)
    a, res = ApolloAdapter(0), _FakeResources()
    a.context = {"organization_id": "org_1", "resources": res}
    by_email = a.validate_input("contact.phone", {"email": "John.Doe@Company.com"})
    _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 77}, [PENDING] * 7)
    resp = a.execute("contact.phone", by_email, None)
    o = a.classify("contact.phone", resp)
    assert resp.status_code == 408 and o.kind == "provider_timeout" and not o.billable and "retry" in o.detail
    assert a.cost("contact.phone", by_email, resp) == (credit, "estimated")
    kept = res.get(PHONE_PENDING_KIND, "email:john.doe@company.com")
    assert kept["external_id"] == "77" and kept["meta"]["person"]["linkedin_url"]
    calls, waits = _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 99},
                               [_reveal([_number("+447700900123", "mobile")])])
    resp = a.execute("contact.phone", by_email, None)
    assert [c[0] for c in calls] == ["poll"] and calls[0][1].endswith("/webhook_result/77") and waits == []
    assert a.classify("contact.phone", resp).kind == "succeeded"
    assert a.cost("contact.phone", by_email, resp) == (8 * credit, "estimated")
    assert a.normalize("contact.phone", resp)["phone"] == "+447700900123"
    assert res.get(PHONE_PENDING_KIND, "email:john.doe@company.com") is None
    res.put(PHONE_PENDING_KIND, "email:john.doe@company.com", "77", {"at": datetime.now(timezone.utc).isoformat()})
    calls, _ = _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 99}, [PENDING, PENDING, _reveal([_number("+447700900123", "mobile")])])
    resp = a.execute("contact.phone", by_email, None)
    assert [c[0] for c in calls] == ["poll", "poll", "poll"] and a.classify("contact.phone", resp).kind == "succeeded"
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    res.put(PHONE_PENDING_KIND, "email:john.doe@company.com", "77", {"at": old})
    calls, _ = _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 99}, [_reveal([_number("+447700900123", "mobile")])])
    a.execute("contact.phone", by_email, None)
    assert [c[0] for c in calls] == ["match", "poll"] and calls[1][1].endswith("/webhook_result/99")
    res.put(PHONE_PENDING_KIND, "email:john.doe@company.com", "77", {"at": datetime.now(timezone.utc).isoformat()})
    calls, _ = _fake_phone(monkeypatch, {"person": PERSON_OK, "request_id": 99},
                           [(404, {"error_code": "not_found"}), _reveal([_number("+447700900123", "mobile")])])
    a.execute("contact.phone", by_email, None)
    assert [c[0] for c in calls] == ["poll", "match", "poll"]
    from app.adapters.apollo import _reveal_key
    assert _reveal_key({"profile_url": "https://www.linkedin.com/in/JohnDoe/?x=1"}) == "linkedin:johndoe"


def test_contact_phone_waterfall_runs_cheapest_first():
    from app.catalog import wired_providers
    from app.routing import rank
    assert wired_providers("contact.phone") == ["leadmagic", "apollo", "findymail"]
    assert [c.provider for c in rank("contact.phone", "best_value", None, None)] == ["leadmagic", "apollo", "findymail", "dataforb2b"]

