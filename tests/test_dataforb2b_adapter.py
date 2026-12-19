import httpx
import pytest

from app.adapters import LIVE_ADAPTERS, wired_capabilities, wired_platforms
from app.adapters import dataforb2b as d
from app.adapters.base import RawProviderResponse
from app.adapters.dataforb2b import ENDPOINTS, DataForB2BAdapter, _body
from app.catalog import CAPABILITIES, PROVIDERS
from app.config import get_settings
from app.errors import ApiError


def _resp(status, body):
    return RawProviderResponse(status_code=status, payload=body, duration_ms=10)


# Recorded-style answers, shaped like the provider's documented examples, with invented people.
PROFILE = {
    "id": "prof_TESTjanedoe0001",
    "first_name": "Jane", "last_name": "Doe",
    "headline": "Head of Finance at Example Corp",
    "location": "Boston, Massachusetts, United States", "country": "US", "industry": "Financial Services",
    "summary": "Finance lead for B2B software companies.",
    "profile_picture_url": "https://media.example.com/jane.jpg",
    "last_updated": "2026-11-05T19:46:34Z",
    "links": {"linkedin": "https://www.linkedin.com/in/jane-doe-example/", "twitter": None, "github": None},
    "experience": [
        {"company": {"id": "org_TESTexample0001", "name": "Example Corp", "url": "https://www.linkedin.com/company/example-corp",
                     "logo_url": None, "size": "51-200", "industry": "Software Development"},
         "title": "Head of Finance", "description": "Runs finance and payroll.", "employment_type": "Full-time",
         "location": "Boston, Massachusetts", "duration_months": 33, "start_date": "2024-03", "end_date": None, "is_current": True},
        {"company": {"id": "org_TESTsample0002", "name": "Sample Labs", "url": "https://www.linkedin.com/company/sample-labs",
                     "logo_url": None, "size": "11-50", "industry": "Accounting"},
         "title": "Senior Accountant", "description": None, "employment_type": "Full-time",
         "location": "Boston, Massachusetts", "duration_months": 40, "start_date": "2020-11", "end_date": "2024-02", "is_current": False},
    ],
    "education": [{"school": {"id": "edu_TEST0001", "name": "Example University", "url": None, "logo_url": None},
                   "degree": "Master of Science - MS", "field_of_study": "Accounting", "start_date": "2018", "end_date": "2020"}],
    "skills": ["Financial Planning", "Payroll"],
    "certifications": [{"name": "Certified Public Accountant", "authority": "Example Board", "url": None,
                        "start_date": "2021-06", "end_date": None}],
    "languages": [{"name": "English", "proficiency": "NATIVE_OR_BILINGUAL"}],
    "metrics": {"followers": 120, "skills_count": 2},
}

COMPANY = {
    "id": "org_TESTexample0001", "name": "Example Corp", "tagline": "Accounting software for small teams",
    "description": "Example Corp builds accounting software.", "industry": "software development",
    "headquarters": {"country": "US", "city": "Boston", "region": "Massachusetts"},
    "founded_year": 2015, "company_type": "PRIVATELY_HELD", "logo_url": "https://media.example.com/logo.png",
    "links": {"website": "https://www.example.com", "linkedin": "https://www.linkedin.com/company/example-corp/",
              "twitter": None},
    "size": {"employees": 120, "range_min": 51, "range_max": 200},
    "metrics": {"followers": 2500}, "signals": {"verified": True, "actively_hiring": True},
    "categories": ["software", "accounting"],
    "locations": [{"country": "US", "city": "Boston", "region": "Massachusetts", "is_headquarters": True}],
    "funding": {"stage": "series_a", "total_rounds": 2, "last_round_amount": 12000000, "last_round_currency": "USD",
                "last_round_date": "2025-06-15",
                "rounds": [{"round": "seed_round", "amount_usd": 2000000, "date": "2022-03-01"},
                           {"round": "series_a", "amount_usd": 12000000, "date": "2025-06-15"}],
                "investors": ["Example Ventures"], "other_investors_count": None},
    "growth": {"percent_1m": 1.2, "percent_6m": 8.5, "percent_12m": 20.0},
    "technologies": [{"name": "HubSpot", "category": "crm", "confidence": "high", "sources": ["job_postings"]}],
}

PEOPLE_PAGE = {"total": 1, "total_is_capped": False, "offset": 0, "count": 1, "has_next_page": False,
               "credits_used": 1, "results": [PROFILE]}
COMPANY_PAGE = {"total": 1, "offset": 0, "count": 1, "has_next_page": False, "credits_used": 1, "results": [COMPANY]}
EMPTY_PAGE = {"total": 0, "offset": 0, "count": 0, "has_next_page": False, "credits_used": 0, "results": []}

JOBS_PAGE = {"total": 1, "offset": 0, "count": 1, "has_next": False, "credits_used": 0.25, "results": [{
    "job_id": "4400000001", "platform": "linkedin", "title": "Backend Engineer",
    "job_url": "https://www.linkedin.com/jobs/view/4400000001", "employment_type": "Full-time",
    "seniority_level": "Mid-Senior level", "job_function": "Engineering", "is_remote": None,
    "company_name": "Example Corp", "company_url": "https://www.linkedin.com/company/example-corp",
    "company_logo_url": None, "industry": None, "location": "Paris, Ile-de-France, France", "salary": None,
    "date_posted": "2026-12-15", "posted_days_ago": 4, "description": None, "status": "open",
    "posted_at": "2026-12-15T09:00:00Z", "company_domain": "example.com"}]}

POST = {"post_id": "7400000000000000001", "platform": "linkedin",
        "url": "https://www.linkedin.com/feed/update/urn:li:activity:7400000000000000001",
        "text": "Anyone have a CRM recommendation for a five-person team?", "created_at": "2026-12-10T14:22:03Z",
        "is_repost": False, "author_handle": "jane-doe-example", "author_name": "Jane Doe",
        "author_bio": "Head of Finance at Example Corp", "author_followers": 120, "author_verified": False,
        "like_count": 8, "comment_count": 3, "repost_count": 0, "view_count": None,
        "author_profile_url": "https://www.linkedin.com/in/jane-doe-example"}
POSTS_PAGE = {"total": 2, "offset": 0, "count": 2, "has_next": False, "credits_used": 6,
              "results": [POST, {**POST, "post_id": "7400000000000000002", "is_repost": True}]}
COMMENTS_PAGE = {"total": 1, "offset": 0, "count": 1, "has_next": False, "credits_used": 2, "results": [{
    "post_id": None, "platform": "linkedin", "url": POST["url"],
    "comments": [{"text": "Try a spreadsheet first.", "created_at": 1765400000000,
                  "author": {"name": "John Roe", "headline": "Founder at Sample Labs",
                             "profile_url": "https://www.linkedin.com/in/john-roe-example"}}]}]}

HIT = {
    "people.search": PEOPLE_PAGE, "company.search": COMPANY_PAGE, "company.enrich": COMPANY_PAGE,
    "company.technologies": COMPANY_PAGE, "company.funding": COMPANY_PAGE,
    "person.enrich": {"profile": PROFILE, "work_email": None, "personal_email": None, "phone": None, "credits_used": 1},
    "contact.find": {"profile": None, "work_email": "jane.doe@example.com", "work_email_provider": "google",
                     "work_email_company": None, "credits_used": 3, "_person": PROFILE, "_domain": "example.com"},
    "contact.phone": {"profile": None, "work_email": None, "phone": "+1 415 555 0123", "credits_used": 0},
    "company.jobs": JOBS_PAGE, "social.search": POSTS_PAGE, "social.posts": POSTS_PAGE, "social.comments": COMMENTS_PAGE,
}
MISS = {
    "people.search": EMPTY_PAGE, "company.search": EMPTY_PAGE, "company.enrich": EMPTY_PAGE,
    "company.technologies": {**COMPANY_PAGE, "results": [{**COMPANY, "technologies": []}]},
    "company.funding": {**COMPANY_PAGE, "results": [{**COMPANY, "funding": None}]},
    "person.enrich": {"detail": "Profile not found"},
    "contact.find": {"profile": None, "work_email": None, "credits_used": 2, "_person": PROFILE},
    "contact.phone": {"profile": None, "phone": None, "credits_used": 0},
    "company.jobs": {**JOBS_PAGE, "results": [], "credits_used": 0},
    "social.search": {**POSTS_PAGE, "results": [], "credits_used": 0},
    "social.posts": {**POSTS_PAGE, "results": [{**POST, "is_repost": True}]},
    "social.comments": {**COMMENTS_PAGE, "results": [{**COMMENTS_PAGE["results"][0], "comments": []}]},
}


def test_registered_with_its_key_setting_and_every_capability_in_the_catalog():
    module, cls, ready = LIVE_ADAPTERS["dataforb2b"]
    assert (module, cls) == ("dataforb2b", "DataForB2BAdapter")
    assert hasattr(get_settings(), "dataforb2b_api_key")
    assert wired_capabilities("dataforb2b") == set(ENDPOINTS)
    assert set(PROVIDERS["dataforb2b"]["capabilities"]) == set(ENDPOINTS)
    for cap in ENDPOINTS:
        assert any(o["provider"] == "dataforb2b" for o in CAPABILITIES[cap]["offers"]), cap
        assert d.PRICING[cap] == {"base": 0, "per_result": 0}
    assert wired_platforms("dataforb2b", "social.search") == ["linkedin", "x"]


def test_people_search_body_maps_each_filter_to_a_column():
    body = _body("people.search", {"titles": ["head of finance", "CFO"], "locations": ["Boston", "US", "UK"],
                                   "industries": ["Software Development"], "company_headcount": ["1-10", "51-200"],
                                   "companies": ["Example Corp"], "query": "payroll", "limit": 10})
    assert body["count"] == 10 and body["offset"] == 0
    assert body["filters"] == {"op": "and", "conditions": [
        {"op": "or", "conditions": [{"column": "current_title", "type": "like", "value": "head of finance"},
                                    {"column": "current_title", "type": "like", "value": "CFO"}]},
        {"op": "or", "conditions": [{"column": "profile_location", "type": "like", "value": "Boston"},
                                    {"column": "profile_country", "type": "=", "value": "US"},
                                    {"column": "profile_country", "type": "=", "value": "GB"}]},
        {"column": "current_company_industry", "type": "in", "value": ["Software Development"]},
        {"column": "current_company_size", "type": "in", "value": ["2-10", "51-200"]},
        {"column": "current_company", "type": "in", "value": ["Example Corp"]},
        {"column": "keyword", "type": "like", "value": "payroll"},
    ]}


@pytest.mark.parametrize("payload", [
    {"titles": ["cfo"], "seniority": ["cxo"]},
    {"company_domains": ["example.com"]},
    {"person_ids": ["p1"]},
    {"titles": ["cfo"], "cursor": "cur_abc"},
    {"companies": ["https://www.linkedin.com/company/example-corp"]},
    {"limit": 25},
])
def test_people_search_leaves_what_it_cannot_filter_to_the_other_routes(payload):
    with pytest.raises(ApiError) as e:
        DataForB2BAdapter(0).validate_input("people.search", payload)
    assert e.value.code == "provider_not_available"


def test_people_search_rows_carry_the_current_role_and_never_an_email():
    a = DataForB2BAdapter(0)
    hit = _resp(200, PEOPLE_PAGE)
    assert a.classify("people.search", hit).kind == "succeeded"
    out = a.normalize("people.search", hit)
    assert out["total"] == 1 and out["has_more"] is False and out["next_cursor"] is None
    assert out["people"] == [{"name": "Jane Doe", "first_name": "Jane", "last_name": "Doe",
                              "headline": "Head of Finance at Example Corp",
                              "location": "Boston, Massachusetts, United States",
                              "current_title": "Head of Finance", "current_company": "Example Corp",
                              "company_domain": "", "linkedin_url": "https://www.linkedin.com/in/jane-doe-example",
                              "email": "", "email_status": "", "seniority": "", "country": "US",
                              "id": "prof_TESTjanedoe0001"}]


def test_company_search_body_and_row():
    body = _body("company.search", {"query": "accounting software", "location": "Boston, MA",
                                    "headcount": ["51-200"], "industries": ["Software Development"]})
    assert body["count"] == 10
    assert body["filters"]["conditions"] == [
        {"column": "keyword", "type": "like", "value": "accounting software"},
        {"op": "or", "conditions": [{"column": "city", "type": "=", "value": "Boston"},
                                    {"column": "region", "type": "=", "value": "Boston"}]},
        {"column": "employee_count", "type": "in", "value": ["51-200"]},
        {"column": "industry", "type": "in", "value": ["software development"]},
    ]
    assert _body("company.search", {"query": "crm", "location": "FR"})["filters"]["conditions"][1] == \
        {"column": "country_iso_code", "type": "=", "value": "FR"}
    row = DataForB2BAdapter(0).normalize("company.search", _resp(200, COMPANY_PAGE))["companies"][0]
    assert row["domain"] == "example.com" and row["universal_name"] == "example-corp"
    assert row["employee_range"] == "51-200" and row["employee_count"] == 120
    assert row["location"] == "Boston, Massachusetts, US" and row["specialties"] == ["software", "accounting"]


def test_company_enrich_looks_the_domain_up_or_enriches_the_page_given():
    p = {"domain": "https://www.Example.com/about"}
    assert d._path("company.enrich", p) == "/search/companies"
    assert _body("company.enrich", p) == {"filters": {"op": "and", "conditions": [
        {"column": "domain", "type": "=", "value": "example.com"}]}, "count": 1, "offset": 0}
    page = {**p, "linkedin_url": "https://www.linkedin.com/company/example-corp/"}
    assert d._path("company.enrich", page) == "/enrich/company"
    assert _body("company.enrich", page) == {"company_identifier": "https://www.linkedin.com/company/example-corp/"}
    a = DataForB2BAdapter(0)
    out = a.normalize("company.enrich", _resp(200, {"company": COMPANY, "credits_used": 1, "_domain": "example.com"}))
    assert out["company"]["name"] == "Example Corp" and out["company"]["domain"] == "example.com"
    assert out["location"] == {"city": "Boston", "state": "Massachusetts", "country": "US"}
    assert out["funding"] == "series_a" and out["funding_rounds"][0]["type"] == "series_a"
    assert out["technologies"] == ["HubSpot"] and out["headcount_growth"]["12m"] == 20.0
    assert "revenue" not in out and "competitors" not in out


def test_technologies_and_funding_read_the_same_row():
    a = DataForB2BAdapter(0)
    tech = a.normalize("company.technologies", _resp(200, {**COMPANY_PAGE, "_domain": "example.com"}))
    assert tech["technologies"] == [{"name": "HubSpot", "category": "crm", "confidence": "high", "sources": ["job_postings"]}]
    funding = a.normalize("company.funding", _resp(200, COMPANY_PAGE))
    assert funding["total_funding"] is None
    assert funding["latest_round"] == {"type": "series_a", "amount": 12000000, "currency": "USD", "date": "2025-06-15"}
    assert [r["date"] for r in funding["funding_rounds"]] == ["2025-06-15", "2022-03-01"]
    assert funding["investors"] == ["Example Ventures"]


def test_person_enrich_from_a_profile_or_from_a_work_email():
    a = DataForB2BAdapter(0)
    url = {"profile_url": "linkedin.com/in/jane-doe-example"}
    assert a.validate_input("person.enrich", url)
    assert _body("person.enrich", url) == {"profile_identifier": "https://linkedin.com/in/jane-doe-example",
                                           "enrich_profile": True}
    assert d._path("person.enrich", {"email": "Jane.Doe@Example.com"}) == "/enrich/reverse-email"
    assert _body("person.enrich", {"email": "Jane.Doe@Example.com"}) == {"email": "jane.doe@example.com"}
    out = a.normalize("person.enrich", _resp(200, {"profile": PROFILE, "match_method": "email_pattern", "credits_used": 1}))
    assert out["person"]["full_name"] == "Jane Doe" and out["person"]["current_company"] == "Example Corp"
    assert out["person"]["linkedin_url"] == "https://www.linkedin.com/in/jane-doe-example"
    assert [r["current"] for r in out["role_history"]] == [True, False]
    assert out["education"][0]["school"] == "Example University"
    assert out["certifications"] == [{"title": "Certified Public Accountant", "issuer": "Example Board",
                                      "date": "2021-06", "url": ""}]
    assert out["languages"] == [{"name": "English", "proficiency": "NATIVE_OR_BILINGUAL"}]
    assert out["match_method"] == "email_pattern"
    assert "followers" not in out["person"] and "honors" not in out
    with pytest.raises(ApiError) as e:
        a.validate_input("person.enrich", {"profile_url": "https://www.linkedin.com/company/example-corp"})
    assert e.value.code == "provider_not_available"


class _Recorder:
    """Stands in for httpx.post: answers from a queue and keeps what was sent."""

    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.sent.append({"url": url, "json": json, "headers": headers})
        status, body = self.answers.pop(0)
        return httpx.Response(status, json=body)


FIND = {"first_name": " Jane ", "last_name": "Doe", "company_domain": "https://www.Example.com/team"}


def test_contact_find_runs_company_person_then_email(monkeypatch):
    monkeypatch.setattr(get_settings(), "dataforb2b_api_key", "test-key", raising=False)
    rec = _Recorder((200, {"total_results": 1}), (200, COMPANY_PAGE), (200, PEOPLE_PAGE),
                    (200, {"profile": None, "work_email": "Jane.Doe@example.com", "work_email_provider": "google",
                           "work_email_company": None, "credits_used": 1}))
    monkeypatch.setattr(d.httpx, "post", rec)
    a = DataForB2BAdapter(0)
    r = a.execute("contact.find", a.validate_input("contact.find", FIND), None)
    assert [s["url"] for s in rec.sent] == ["https://api.dataforb2b.ai/search/count",
                                            "https://api.dataforb2b.ai/search/companies",
                                            "https://api.dataforb2b.ai/search/people",
                                            "https://api.dataforb2b.ai/enrich/profile"]
    assert all(s["headers"]["api_key"] == "test-key" for s in rec.sent)
    assert rec.sent[0]["json"] == {"category": "companies", "filters": {"op": "and", "conditions": [
        {"column": "domain", "type": "=", "value": "example.com"}]}}
    assert rec.sent[2]["json"]["filters"]["conditions"] == [
        {"column": "first_name", "type": "=", "value": "Jane"}, {"column": "last_name", "type": "=", "value": "Doe"},
        {"column": "current_company_id", "type": "in", "value": ["org_TESTexample0001"]}]
    assert rec.sent[3]["json"] == {"profile_identifier": "prof_TESTjanedoe0001", "enrich_work_email": True,
                                   "company_domain": "example.com"}
    assert r.payload["credits_used"] == 3
    assert a.classify("contact.find", r).kind == "succeeded"
    out = a.normalize("contact.find", r)
    assert out["email"] == "jane.doe@example.com" and out["status"] == "unknown" and out["mx_provider"] == "google"
    assert out["person"]["position"] == "Head of Finance"
    assert out["company"] == {"name": "Example Corp", "domain": "example.com"}


@pytest.mark.parametrize("answers,spent,why", [
    ([(200, {"total_results": 0})], 0, "no company"),
    ([(200, {"total_results": 78}), (200, {"total_results": 0})], 0, "several companies use this domain"),
    ([(200, {"total_results": 1}), (200, COMPANY_PAGE), (200, EMPTY_PAGE)], 1, "no person"),
    ([(200, {"total_results": 1}), (200, COMPANY_PAGE), (200, {**PEOPLE_PAGE, "total": 2})], 2, "several people"),
    ([(200, {"total_results": 1}), (200, COMPANY_PAGE), (200, PEOPLE_PAGE), (200, {"work_email": None, "credits_used": 0})], 2, ""),
    ([(200, {"total_results": 1}), (200, COMPANY_PAGE), (200, PEOPLE_PAGE), (404, {"detail": "Profile not found"})], 2, "Profile not found"),
])
def test_contact_find_misses_are_free_and_report_what_was_spent(monkeypatch, answers, spent, why):
    monkeypatch.setattr(d.httpx, "post", _Recorder(*answers))
    a = DataForB2BAdapter(0)
    r = a.execute("contact.find", FIND, None)
    o = a.classify("contact.find", r)
    assert o.kind == "no_match" and o.billable is False and why in o.detail
    assert r.payload["credits_used"] == spent


def test_phone_comes_from_a_profile_url_only():
    a = DataForB2BAdapter(0)
    with pytest.raises(ApiError) as e:
        a.validate_input("contact.phone", {"email": "jane.doe@example.com"})
    assert e.value.code == "provider_not_available"
    assert _body("contact.phone", {"profile_url": "https://www.linkedin.com/in/jane-doe-example"}) == \
        {"profile_identifier": "https://www.linkedin.com/in/jane-doe-example", "enrich_phone": True}
    assert a.normalize("contact.phone", _resp(200, HIT["contact.phone"])) == {"phone": "+1 415 555 0123", "type": ""}


def test_jobs_by_company_name_and_title():
    a = DataForB2BAdapter(0)
    assert _body("company.jobs", {"company": "Example Corp", "query": "backend engineer", "location": "Paris, France",
                                  "posted_within": "week", "limit": 5}) == \
        {"platform": "linkedin", "count": 5, "offset": 0, "company_name": "Example Corp",
         "keyword": "backend engineer", "location": "Paris, France", "date_posted": "past_week"}
    for p in ({"domain": "example.com"}, {"domain": "example.com", "query": "engineer"}, {"company": "example.com"},
              {"company": "https://www.linkedin.com/company/example-corp"}):
        with pytest.raises(ApiError) as e:
            a.validate_input("company.jobs", p)
        assert e.value.code == "provider_not_available"
    job = a.normalize("company.jobs", _resp(200, JOBS_PAGE))["jobs"][0]
    assert job["title"] == "Backend Engineer" and job["company"] == "Example Corp"
    assert job["url"] == "https://www.linkedin.com/jobs/view/4400000001" and job["posted_at"] == "2026-12-15T09:00:00Z"
    assert job["experience_level"] == "Mid-Senior level" and job["company_domain"] == "example.com"


def test_social_search_posts_and_comments():
    a = DataForB2BAdapter(0)
    assert _body("social.search", {"platform": "x", "query": "crm recommendation", "sort": "date",
                                   "posted_within": "24h", "limit": 10}) == \
        {"platform": "twitter", "keyword": "crm recommendation", "count": 10, "sort_by": "date_posted",
         "date_posted": "past_24h"}
    for cap, p in (("social.search", {"platform": "reddit", "query": "crm"}),
                   ("social.search", {"platform": "linkedin", "query": "crm", "posted_within": "year"}),
                   ("social.posts", {"platform": "linkedin", "handle": "company/example-corp"}),
                   ("social.posts", {"platform": "x", "handle": "janedoe"}),
                   ("social.comments", {"url": "https://www.youtube.com/watch?v=abc"})):
        with pytest.raises(ApiError) as e:
            a.validate_input(cap, p)
        assert e.value.code == "provider_not_available", (cap, p)
    assert _body("social.posts", {"platform": "linkedin", "handle": "jane-doe-example"})["author_profile_url"] == \
        "https://www.linkedin.com/in/jane-doe-example"
    posts = a.normalize("social.posts", _resp(200, POSTS_PAGE))["posts"]
    assert len(posts) == 1, "a plain repost is left out of a profile's own posts"
    assert posts[0]["author"] == "Jane Doe" and posts[0]["engagement"] == {"likes": 8, "replies": 3, "reposts": 0, "views": None}
    assert posts[0]["author_url"] == "https://www.linkedin.com/in/jane-doe-example"
    assert len(a.normalize("social.search", _resp(200, POSTS_PAGE))["posts"]) == 2
    assert a.validate_input("social.comments", {"url": POST["url"]})
    assert _body("social.comments", {"url": POST["url"], "limit": 20}) == \
        {"post_url": POST["url"], "include": ["comments"], "engagement_count": 20}
    comments = a.normalize("social.comments", _resp(200, COMMENTS_PAGE))["comments"]
    assert comments == [{"text": "Try a spreadsheet first.", "author": "John Roe", "created_at": "2025-12-10T20:53:20Z",
                         "author_url": "https://www.linkedin.com/in/john-roe-example",
                         "author_headline": "Founder at Sample Labs"}]


@pytest.mark.parametrize("cap", sorted(ENDPOINTS))
def test_each_capability_reads_a_hit_a_miss_and_an_error(cap):
    a = DataForB2BAdapter(0)
    hit = a.classify(cap, _resp(200, HIT[cap]))
    assert hit.kind == "succeeded" and hit.billable
    assert set(a.normalize(cap, _resp(200, HIT[cap]))) & set(CAPABILITIES[cap]["output_fields"])
    code = 404 if cap == "person.enrich" else 200
    miss = a.classify(cap, _resp(code, MISS[cap]))
    assert miss.kind == "no_match" and miss.billable is False
    assert a.classify(cap, _resp(404, {"detail": "Not found"})).kind == "no_match"
    for status, kind, word in ((401, "provider_error", "credentials"), (403, "provider_error", "credentials"),
                               (402, "provider_error", "Insufficient credits"), (500, "provider_error", "HTTP 500"),
                               (503, "provider_error", "HTTP 503"), (429, "provider_rate_limited", "rate limit"),
                               (408, "provider_timeout", "timed out")):
        body = {"detail": {"error": "Insufficient credits", "available_credits": 0}} if status == 402 else {"detail": "x"}
        o = a.classify(cap, _resp(status, body))
        assert o.kind == kind and o.billable is False and word in o.detail, (cap, status)


def test_cost_reads_credits_used_and_quotes_are_zero():
    a = DataForB2BAdapter(0)
    assert a.cost("people.search", {}, _resp(200, PEOPLE_PAGE)) == (0, "estimated")
    assert a.cost("people.search", {}, _resp(500, {"detail": "x"})) == (0, "estimated")
    assert a.quote("people.search", {"titles": ["cfo"], "limit": 50}).price_micro == 0
    assert a.delivered_price_micro("people.search", {}, _resp(200, PEOPLE_PAGE)) == 0
    assert a.delivered_price_micro("person.enrich", {}, _resp(200, HIT["person.enrich"])) is None


def test_execute_sends_the_key_header_and_reads_a_timeout(monkeypatch):
    monkeypatch.setattr(get_settings(), "dataforb2b_api_key", "test-key", raising=False)
    rec = _Recorder((200, PEOPLE_PAGE))
    monkeypatch.setattr(d.httpx, "post", rec)
    a = DataForB2BAdapter(0)
    r = a.execute("people.search", {"titles": ["cfo"]}, None)
    assert r.status_code == 200 and rec.sent[0]["url"] == "https://api.dataforb2b.ai/search/people"
    assert rec.sent[0]["headers"]["api_key"] == "test-key"

    def slow(*args, **kwargs):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(d.httpx, "post", slow)
    r = a.execute("company.enrich", {"domain": "example.com"}, None)
    assert r.status_code == 408 and a.classify("company.enrich", r).kind == "provider_timeout"


@pytest.mark.parametrize("counts,searched_with_verified", [
    ([{"total_results": 1}], False),
    ([{"total_results": 4}, {"total_results": 1}], True),
])
def test_company_lookup_by_domain_reads_the_main_page(monkeypatch, counts, searched_with_verified):
    answers = [(200, c) for c in counts] + [(200, COMPANY_PAGE)]
    rec = _Recorder(*answers)
    monkeypatch.setattr(d.httpx, "post", rec)
    a = DataForB2BAdapter(0)
    r = a.execute("company.enrich", a.validate_input("company.enrich", {"domain": "example.com"}), None)
    search = rec.sent[-1]
    assert search["url"] == "https://api.dataforb2b.ai/search/companies" and search["json"]["count"] == 1
    verified = {"column": "page_verified", "type": "=", "value": True}
    assert (verified in search["json"]["filters"]["conditions"]) is searched_with_verified
    assert a.classify("company.enrich", r).kind == "succeeded"


@pytest.mark.parametrize("counts", [
    [{"total_results": 0}],
    [{"total_results": 78}, {"total_results": 0}],
    [{"total_results": 25}, {"total_results": 2}],
])
def test_company_lookup_on_a_shared_domain_is_a_free_miss(monkeypatch, counts):
    rec = _Recorder(*[(200, c) for c in counts])
    monkeypatch.setattr(d.httpx, "post", rec)
    a = DataForB2BAdapter(0)
    r = a.execute("company.funding", {"domain": "example.com"}, None)
    assert all(s["url"].endswith("/search/count") for s in rec.sent)
    o = a.classify("company.funding", r)
    assert o.kind == "no_match" and o.billable is False
    assert r.payload["credits_used"] == 0
