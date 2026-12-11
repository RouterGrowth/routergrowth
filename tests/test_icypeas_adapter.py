
import importlib

import pytest

from app.adapters import icypeas
from app.adapters.base import RawProviderResponse
from app.adapters.icypeas import CREDIT_USD, PRICING, IcypeasAdapter, _body, _search_body
from app.catalog import provider_status, wired_providers
from app.config import get_settings
from app.errors import ApiError


def _resp(status, body):
    return RawProviderResponse(status_code=status, payload=body, duration_ms=10)


def _row(status, email="", certainty="", external_id="", _id=""):
    emails = [{"email": email, "certainty": certainty, "mxRecords": ["google.com"], "mxProvider": "google"}] if email else []
    return {"_id": _id, "status": status, "userData": {"externalId": external_id},
            "results": {"firstname": "Jane", "lastname": "Doe", "emails": emails}}


def _done(row, query=None):
    return _resp(200, {"success": True, "item": row, "search_id": "s1", "query": query or {}})


FIND = {"first_name": " Jane ", "last_name": "Doe", "company_domain": "https://www.Icypeas.com/team"}


class _Http:

    def __init__(self, reads):
        self.reads, self.calls = list(reads), []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append((url.rsplit("/api", 1)[1], json))
        if url.endswith(icypeas.READ_PATH):
            code, body = self.reads.pop(0)
            return _FakeResponse(code, body(json) if callable(body) else body)
        return _FakeResponse(200, {"success": True, "item": {"status": "NONE", "_id": "s1"}})


class _FakeResponse:
    def __init__(self, code, body):
        self.status_code, self._body, self.content, self.text = code, body, b"x", str(body)

    def json(self):
        return self._body


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(icypeas.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(icypeas.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr(icypeas, "_last_read", 0.0)
    icypeas._rows.clear()
    icypeas._waiting.clear()
    monkeypatch.setattr(get_settings(), "icypeas_api_key", "key", raising=False)
    return now


def test_bodies():
    assert _body("contact.find", FIND, "x1") == {"firstname": "Jane", "lastname": "Doe",
                                                 "domainOrCompany": "icypeas.com", "custom": {"externalId": "x1"}}
    assert _body("contact.verify", {"email": " A@Icypeas.com "}, "x2") == {"email": "a@icypeas.com",
                                                                          "custom": {"externalId": "x2"}}


def test_find_queues_then_reads_the_result_by_id(monkeypatch, clock):
    http = _Http([(200, {"success": True, "items": [_row("IN_PROGRESS")]}),
                  (200, {"success": True, "items": [_row("DEBITED", "jane.doe@icypeas.com", "ultra_sure")]})])
    monkeypatch.setattr(icypeas.httpx, "post", http)
    a = IcypeasAdapter(0)
    r = a.execute("contact.find", FIND, None)
    assert [c[0] for c in http.calls] == ["/email-search", icypeas.READ_PATH, icypeas.READ_PATH]
    assert http.calls[1][1] == {"id": "s1"}
    assert clock[0] - 1000.0 >= icypeas.FIRST_READ_S + icypeas.READ_GAP_S
    assert a.classify("contact.find", r).kind == "succeeded"
    assert a.cost("contact.find", FIND, r) == (round(CREDIT_USD * 1_000_000), "estimated")
    out = a.normalize("contact.find", r)
    assert out["email"] == "jane.doe@icypeas.com" and out["status"] == "valid" and out["mx_provider"] == "google"
    assert out["company"]["domain"] == "icypeas.com" and out["person"]["first_name"] == "Jane"


def test_lookups_waiting_together_share_one_page_read(monkeypatch, clock):
    icypeas._waiting["email-search"] = 1

    def page(sent):
        mine = _row("DEBITED", "a@b.com", "very_sure", external_id=sent_ids[0], _id="s1")
        return {"success": True, "items": [mine, _row("DEBITED", "other@b.com", "probable", _id="s2")]}

    http = _Http([(200, page)])
    monkeypatch.setattr(icypeas.httpx, "post", http)
    sent_ids = []
    monkeypatch.setattr(icypeas.uuid, "uuid4", lambda: type("U", (), {"hex": sent_ids.append("ext1") or "ext1"})())
    r = IcypeasAdapter(0).execute("contact.find", FIND, None)
    assert http.calls[1][1] == {"mode": "single", "type": "email-search", "limit": 100}
    assert r.payload["item"]["results"]["emails"][0]["email"] == "a@b.com"
    assert icypeas._rows["s2"][1]["results"]["emails"][0]["email"] == "other@b.com"
    assert icypeas._waiting["email-search"] == 1


def test_a_lookup_missing_from_the_shared_page_is_read_by_id_next(monkeypatch, clock):
    icypeas._waiting["email-search"] = 1
    http = _Http([(200, {"success": True, "items": [_row("DEBITED", "other@b.com", "probable", _id="s9")]}),
                  (200, {"success": True, "items": [_row("NOT_FOUND")]})])
    monkeypatch.setattr(icypeas.httpx, "post", http)
    a = IcypeasAdapter(0)
    r = a.execute("contact.find", FIND, None)
    assert http.calls[2][1] == {"id": "s1"}
    assert a.classify("contact.find", r).kind == "no_match" and a.cost("contact.find", FIND, r) == (0, "estimated")


def test_a_rate_limited_read_waits_and_a_lookup_that_never_finishes_times_out(monkeypatch, clock):
    http = _Http([(429, {})] + [(200, {"success": True, "items": [_row("IN_PROGRESS")]})] * 20)
    monkeypatch.setattr(icypeas.httpx, "post", http)
    a = IcypeasAdapter(0)
    r = a.execute("contact.find", FIND, None)
    assert r.status_code == 408 and r.payload["search_id"] == "s1"
    assert a.classify("contact.find", r).kind == "provider_timeout"
    assert a.cost("contact.find", FIND, r) == (None, None)
    reads = [c for c in http.calls if c[0] == icypeas.READ_PATH]
    assert len(reads) <= icypeas.DEADLINE_S / icypeas.READ_GAP_S + 1
    assert icypeas._waiting["email-search"] == 0


def test_refused_input_and_account_errors(monkeypatch, clock):
    a = IcypeasAdapter(0)
    bad = _FakeResponse(200, {"success": False, "validationErrors": [{"message": "first_last_mandatory_discovery_error"}]})
    monkeypatch.setattr(icypeas.httpx, "post", lambda *args, **kw: bad)
    r = a.execute("contact.find", FIND, None)
    o = a.classify("contact.find", r)
    assert r.status_code == 422 and o.kind == "no_match" and "first_last_mandatory" in o.detail
    assert "credentials" in a.classify("contact.find", _resp(401, {})).detail
    assert a.classify("contact.find", _resp(429, {})).kind == "provider_rate_limited"
    assert "out of credits" in a.classify("contact.find", _done(_row("INSUFFICIENT_FUNDS"))).detail
    assert a.classify("contact.find", _done(_row("ABORTED"))).kind == "provider_error"
    assert a.classify("contact.find", _done(_row("BAD_INPUT"))).kind == "no_match"
    with pytest.raises(ApiError):
        a.validate_input("contact.verify", {"email": "nope"})
    with pytest.raises(ApiError) as e:
        a.validate_input("contact.phone", {"email": "a@b.com"})
    assert e.value.code == "provider_not_available"


def test_find_certainty_reads_as_valid_or_risky():
    a = IcypeasAdapter(0)
    probable = _done(_row("FOUND", "a@b.com", "probable"), {"domainOrCompany": "b.com"})
    assert a.classify("contact.find", probable).billable
    assert a.normalize("contact.find", probable)["status"] == "risky"
    assert a.normalize("contact.find", probable)["certainty"] == "probable"


def test_verify_verdicts():
    a = IcypeasAdapter(0)
    tenth = round(0.1 * CREDIT_USD * 1_000_000)
    for certainty, status in (("ultra_sure", "valid"), ("undeliverable", "invalid")):
        r = _done(_row("DEBITED", "a@b.com", certainty))
        assert a.classify("contact.verify", r).kind == "succeeded", certainty
        assert a.normalize("contact.verify", r)["status"] == status
        assert a.cost("contact.verify", {}, r) == (tenth, "estimated")
    probable = _done(_row("DEBITED", "a@b.com", "probable"))
    o = a.classify("contact.verify", probable)
    assert o.kind == "no_match" and not o.billable and "probable" in o.detail
    assert a.cost("contact.verify", {}, probable) == (tenth, "estimated")
    unknown = _done(_row("NOT_FOUND"), {"email": "a@b.com"})
    o = a.classify("contact.verify", unknown)
    assert o.kind == "no_match" and not o.billable
    assert a.cost("contact.verify", {}, unknown) == (tenth, "estimated")
    assert not a.classify("contact.verify", _done(_row("DEBITED_NOT_FOUND", "a@b.com", "not_found"))).billable
    assert a.normalize("contact.verify", _done(_row("NOT_FOUND"), {"email": "a@b.com"})) == {
        "email": "a@b.com", "status": "unknown", "certainty": "", "catch_all": None, "mx_provider": "", "mx_records": []}




PEOPLE = {"titles": ["CTO", "Head of Engineering"], "locations": ["FR"], "industries": ["financial services"],
          "companies": ["Qonto", "https://www.linkedin.com/company/alan/"], "company_domains": ["https://www.Swile.co/"],
          "company_headcount": ["51-200", "201-500"], "query": "payments", "limit": 40}


def test_people_filters_become_an_icypeas_query():
    assert _search_body("people.search", PEOPLE) == {
        "query": {"currentJobTitle": {"include": ["CTO", "Head of Engineering"]},
                  "location": {"include": ["FR"]},
                  "currentCompany.industry": {"include": ["Financial Services"]},
                  "currentCompanyName": {"include": ["Qonto"]},
                  "currentCompanyId": {"include": ["https://www.linkedin.com/company/alan/"]},
                  "currentCompanyWebsite": {"include": ["swile.co"]},
                  "keyword": {"include": ["payments"]},
                  "currentCompany.headcount": {">=": 51, "<=": 500}},
        "pagination": {"size": 40}}
    open_ended = _search_body("people.search", {"seniority": ["vp", "cxo"], "company_headcount": ["10001+"]})
    assert open_ended["query"]["currentJobTitle"]["include"][:2] == ["VP", "Vice President"]
    assert open_ended["query"]["currentCompany.headcount"] == {">=": 10001} and open_ended["pagination"] == {"size": 25}
    assert _search_body("company.search", {"query": " marketing agency ", "location": "Lyon"}) == {
        "query": {"keyword": {"include": ["marketing agency"]}, "location": {"include": ["Lyon"]}},
        "pagination": {"size": 10}}


def test_company_search_filters_on_headcount_and_industry():
    body = _search_body("company.search", {"query": "fintech", "location": "Berlin", "headcount": ["51-200"],
                                           "industries": ["financial services", "Financial Services"], "limit": 20})
    assert body == {"query": {"keyword": {"include": ["fintech"]}, "location": {"include": ["Berlin"]},
                              "headcount": {">=": 51, "<=": 200}, "industry": {"include": ["Financial Services"]}},
                    "pagination": {"size": 20}}
    wide = _search_body("company.search", {"query": "saas", "headcount": ["201-500", "51-200"]})
    assert wide["query"]["headcount"] == {">=": 51, "<=": 500}
    assert _search_body("company.search", {"query": "saas", "headcount": ["10001+"]})["query"]["headcount"] == {">=": 10001}


@pytest.mark.parametrize("payload", [
    {"query": "fintech", "industries": ["Fintech"]},
    {"query": "fintech", "headcount": ["1-10", "51-200"]},
])
def test_company_searches_icypeas_cannot_filter_go_to_another_route(payload):
    with pytest.raises(ApiError) as e:
        IcypeasAdapter(0).validate_input("company.search", payload)
    assert e.value.code == "provider_not_available"


@pytest.mark.parametrize("payload, code", [
    ({"titles": ["CTO"], "seniority": ["vp"]}, "provider_not_available"),
    ({"seniority": ["entry"]}, "provider_not_available"),
    ({"titles": ["CTO"], "company_headcount": ["1-10", "51-200"]}, "provider_not_available"),
    ({"person_ids": ["abc"]}, "provider_not_available"),
    ({"titles": ["CTO"], "limit": 201}, "provider_not_available"),
    ({"titles": ["CTO"], "industries": ["fintech"]}, "provider_not_available"),
    ({"limit": 5}, "invalid_request"),
])
def test_people_searches_icypeas_cannot_serve_go_to_another_route(payload, code):
    with pytest.raises(ApiError) as e:
        IcypeasAdapter(0).validate_input("people.search", payload)
    assert e.value.code == code


def test_people_industries_filter_on_linkedin_names():
    q = _search_body("people.search", {"titles": ["Gérant"], "industries": ["construction", "Specialty Trade Contractors"]})
    assert q["query"]["currentCompany.industry"] == {"include": ["Construction", "Specialty Trade Contractors"]}
    assert "currentCompany.keyword" not in q["query"]
    with pytest.raises(ApiError) as e:
        IcypeasAdapter(0).validate_input("people.search", {"titles": ["Gérant", "Owner"], "industries": ["skilled trades"]})
    assert e.value.code == "provider_not_available"
    assert "skilled trades is not one" in e.value.message and "Specialty Trade Contractors" in e.value.message


def _lead(name, company, website="", page=""):
    return {"firstname": name, "lastname": "X", "profileUrl": f"https://www.linkedin.com/in/{name.lower()}",
            "lastJobTitle": "Chief Technology Officer", "lastCompanyName": company,
            "lastCompanyWebsite": website, "lastCompanyUrl": page}


def _searched(monkeypatch, payload, leads):
    monkeypatch.setattr(get_settings(), "icypeas_api_key", "key", raising=False)
    monkeypatch.setattr(icypeas.httpx, "post", lambda *a, **kw: _FakeResponse(200, {"success": True, "total": 99, "leads": leads}))
    a = IcypeasAdapter(0)
    return a, a.execute("people.search", a.validate_input("people.search", payload), None)




def test_a_page_with_nobody_at_the_company_is_a_free_miss(monkeypatch):
    a, r = _searched(monkeypatch, {"titles": ["CTO"], "company_domains": ["medium.com"]},
                     [_lead("Brent", "Tarmac.IO", "https://tarmac.io")])
    o = a.classify("people.search", r)
    assert o.kind == "no_match" and not o.billable and "none at the requested company" in o.detail
    assert a.cost("people.search", {}, r)[0] == round(0.02 * CREDIT_USD * 1_000_000)
    a, r = _searched(monkeypatch, {"companies": ["https://www.linkedin.com/company/acme/", "Acme"], "company_domains": ["acme.com"]},
                     [_lead("A", "Acme Labs", "https://careers.acme.com"), _lead("B", "Acme Holdings", "", "https://www.linkedin.com/company/acme/"),
                      _lead("C", "Acme Holdings", "acmeholdings.com")])
    assert [p["first_name"] for p in a.normalize("people.search", r)["people"]] == ["A", "B"]
    a, r = _searched(monkeypatch, {"titles": ["CTO"], "locations": ["FR"]}, [_lead("D", "Anything")])
    assert len(a.normalize("people.search", r)["people"]) == 1 and "removed_other_employer" not in a.normalize("people.search", r)




def test_company_rows_and_a_refused_query(monkeypatch):
    a = IcypeasAdapter(0)
    monkeypatch.setattr(get_settings(), "icypeas_api_key", "key", raising=False)
    found = {"success": True, "total": 845, "leads": [{
        "name": "Trammell Crow Company", "lid": "trammell-crow-company", "urn": "urn:li:fs_salesCompany:2320",
        "url": "https://www.linkedin.com/company/trammell-crow-company/", "description": "A developer.",
        "address": "Dallas, Texas, United States", "numberOfEmployees": 989, "industry": "Real Estate",
        "website": "http://www.trammellcrow.com", "specialties": ["Office"], "employeeGrowth": [], "_id": "x1"}]}
    sent = []
    monkeypatch.setattr(icypeas.httpx, "post",
                        lambda url, json=None, headers=None, timeout=None: sent.append((url, json, headers)) or _FakeResponse(200, found))
    r = a.execute("company.search", {"query": "real estate developer", "location": "US", "limit": 2}, None)
    assert sent[0][0].endswith("/api/find-companies") and sent[0][1]["pagination"] == {"size": 2}
    assert sent[0][2]["Authorization"] == "key"
    assert a.classify("company.search", r).kind == "succeeded"
    company = a.normalize("company.search", r)["companies"][0]
    assert company["domain"] == "trammellcrow.com" and company["universal_name"] == "trammell-crow-company"
    assert company["linkedin_url"] == "https://www.linkedin.com/company/trammell-crow-company"
    assert company["employee_range"] == "501-1000" and company["employee_count"] == 989 and company["location"] == "Dallas, Texas, United States"
    assert company["specialties"] == ["Office"]
    found["leads"][0]["specialties"] = [{"value": "fintech"}, {"value": " "}, {"other": "x"}, "BNPL"]
    assert a.normalize("company.search", a.execute("company.search", {"query": "x"}, None))["companies"][0]["specialties"] == ["fintech", "BNPL"]
    refused = _FakeResponse(200, {"success": False, "validationErrors": [{"message": "validation_string_enum", "field": "industry"}]})
    monkeypatch.setattr(icypeas.httpx, "post", lambda *args, **kw: refused)
    r = a.execute("company.search", {"query": "x"}, None)
    o = a.classify("company.search", r)
    assert o.kind == "provider_error" and "validation_string_enum" in o.detail


class _Cursors:

    def __init__(self):
        self.rows, self.pruned = {}, 0

    def get(self, kind, name):
        row = self.rows.get((kind, name))
        return {"external_id": row[0], "meta": dict(row[1]), "name": name} if row else None

    def put(self, kind, name, external_id, meta=None):
        self.rows[(kind, name)] = (external_id, meta or {})

    def prune(self, kind, older_than):
        self.pruned += 1
        return 0


def test_people_search_walks_every_page_with_a_cursor(monkeypatch):
    a = IcypeasAdapter(0)
    store = _Cursors()
    a.context = {"resources": store}
    monkeypatch.setattr(get_settings(), "icypeas_api_key", "key", raising=False)
    big = "x" * 18_000
    pages = {None: (["a", "b"], big + "1"), big + "1": (["c", "d"], big + "2"), big + "2": (["e"], big + "3")}
    sent = []

    def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        ids, token = pages[json["pagination"].get("token")]
        return _FakeResponse(200, {"success": True, "total": 5, "pagination": {"token": token, "size": 2},
                                   "leads": [{"firstname": i, "profileUrl": f"https://www.linkedin.com/in/{i}",
                                              "lastCompanyWebsite": "https://www.example.gov/"} for i in ids]})

    monkeypatch.setattr(icypeas.httpx, "post", post)
    search, seen, cursor = {"company_domains": ["example.gov"], "limit": 2}, [], None
    for _ in range(5):
        r = a.execute("people.search", a.validate_input(
            "people.search", {**search, **({"cursor": cursor} if cursor else {})}), None)
        assert "token" not in str(r.payload.get("pagination"))
        out = a.normalize("people.search", r)
        seen += [p["first_name"] for p in out["people"]]
        cursor = out["next_cursor"]
        assert out["total"] == 5 and out["has_more"] is (cursor is not None)
        assert cursor is None or (cursor.startswith("cur_") and len(cursor) < 30)
        if cursor is None:
            break
    assert seen == ["a", "b", "c", "d", "e"]
    assert [s["pagination"].get("token") for s in sent] == [None, big + "1", big + "2"]
    assert all(s["query"] == sent[0]["query"] for s in sent)
    assert store.pruned == 2


def test_a_cursor_from_other_filters_unknown_or_garbage_is_invalid():
    store = _Cursors()
    cursor = icypeas._save_cursor(store, icypeas._people_query({"titles": ["CTO"]}), "tok", 200)
    assert _search_body("people.search", {"titles": ["CTO"], "cursor": cursor}, store)["pagination"] == {"size": 25, "token": "tok"}
    for payload in ({"titles": ["CFO"], "cursor": cursor}, {"titles": ["CTO"], "cursor": "cur_unknown"},
                    {"titles": ["CTO"], "cursor": "not-a-cursor"}, {"titles": ["CTO"], "cursor": ""}):
        with pytest.raises(ApiError) as e:
            icypeas.continue_search(payload, {}, store)
        assert e.value.code == "invalid_cursor" and e.value.status_code == 400
    with pytest.raises(ApiError) as e:
        IcypeasAdapter(0).validate_input("people.search", {"titles": ["CTO"], "cursor": "garbage"})
    assert e.value.code == "invalid_cursor"
    assert icypeas.continue_search({"titles": ["CTO"], "cursor": cursor}, {"max_cost": "1"}, store) == {"max_cost": "1", "provider": "icypeas"}
    with pytest.raises(ApiError) as e:
        icypeas.continue_search({"titles": ["CTO"], "cursor": cursor}, {"provider": "apollo"}, store)
    assert e.value.code == "invalid_request"


def test_people_search_run_with_a_cursor(signed_up):
    from app.db import SessionLocal
    from app.executor import ResourceStore

    c, h = signed_up["client"], signed_up["headers"]
    before = c.get("/v1/wallet", headers=h).json()["balance"]
    for garbage in ("garbage", "cur_not_this_workspaces"):
        bad = c.post("/v1/run", headers=h, json={"capability": "people.search",
                                                  "input": {"titles": ["CTO"], "cursor": garbage}})
        assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_cursor"
    assert c.get("/v1/wallet", headers=h).json()["balance"] == before
    with SessionLocal() as db:
        cursor = icypeas._save_cursor(ResourceStore(db, signed_up["org"], "icypeas"),
                                      icypeas._people_query({"titles": ["CTO"]}), "tok", 25)
    r = c.post("/v1/run", headers=h, json={"capability": "people.search",
                                            "input": {"titles": ["CTO"], "cursor": cursor}}).json()
    assert [a["provider"] for a in r["attempts"]] == ["icypeas"]
    inspect = c.post("/v1/inspect", headers=h, json={"capability": "people.search"}).json()
    assert "cursor" in str(inspect) and "next_cursor" in str(inspect)


def test_resource_store_prunes_only_old_rows_of_its_kind(signed_up):
    from datetime import timedelta

    from app.db import SessionLocal
    from app.executor import ResourceStore
    from app.models import OrganizationResource

    with SessionLocal() as db:
        store = ResourceStore(db, signed_up["org"], "icypeas")
        store.put("search_cursor", "cur_old", "k", {"t": "a"})
        store.put("search_cursor", "cur_new", "k", {"t": "b"})
        store.put("other", "keep", "k", {})
        old = db.query(OrganizationResource).filter_by(name="cur_old").one()
        old.updated_at = old.updated_at - timedelta(days=8)
        db.commit()
        assert store.prune("search_cursor", timedelta(days=7)) == 1
        assert store.get("search_cursor", "cur_old") is None
        assert store.get("search_cursor", "cur_new") and store.get("other", "keep")
