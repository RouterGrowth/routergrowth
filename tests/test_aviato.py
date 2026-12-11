import pytest

import app.adapters.aviato as av
from app.adapters.base import RawProviderResponse
from app.errors import ApiError

pytestmark = pytest.mark.usefixtures("reference_rate")

SEED = {"id": 378792, "announcedOn": "2023-08-16T00:00:00.000Z", "moneyRaised": 1_100_000, "name": "Pre Seed Round - Vegapay", "stage": "Pre Seed",
        "leadPersonInvestorList": [], "personInvestorList": [{"id": "p1", "fullName": "Arun Venkatachalam", "entityType": "person"}],
        "leadCompanyInvestorList": [], "companyInvestorList": [], "companyID": "c1"}
SERIES_A = {"id": 9, "announcedOn": "2026-11-26T00:00:00.000Z", "moneyRaised": 10_000_000, "valuation": 40_900_000, "name": "Series A - Vegapay",
            "stage": "Series A", "leadCompanyInvestorList": [{"id": "f1", "name": "Vertex Ventures"}, {"id": "f2", "name": "Prosus"}],
            "companyInvestorList": [{"id": "f2", "name": "Prosus"}, {"id": "f3", "name": "Arkam"}], "leadPersonInvestorList": [],
            "personInvestorList": [{"id": "p1", "firstName": "Arun", "lastName": "Venkatachalam"}], "companyID": "c1"}
ACCELERATOR = {"id": 1822808, "announcedOn": "2018-06-04T00:00:00.000Z", "name": "Non Equity Assistance - Bosch", "stage": "Accelerator/Inc",
               "leadPersonInvestorList": [], "personInvestorList": [], "leadCompanyInvestorList": [],
               "companyInvestorList": [{"id": "x", "name": "VentureOut"}]}


class _Resp:
    def __init__(self, status_code, body):
        self.status_code, self._body, self.content, self.text = status_code, body, b"x", ""

    def json(self):
        return self._body


def _alexandria(item: dict) -> dict:
    return {"success": True, "scrape_id": "s1", "data": {"alexandria": [{"provider": "aviato", "capability": "companies/funding-rounds", **item}]}}


def _rounds(*rows, credits=0, total=None):
    return _alexandria({"creditsCost": credits, "data": {"fundingRounds": list(rows), "pages": 1, "totalResults": len(rows) if total is None else total}})


NOT_FOUND = _alexandria({"error": {"code": "not_found", "message": "Aviato has no record for this lookup.", "status": 404}})


@pytest.fixture
def calls(monkeypatch):
    sent = []
    monkeypatch.setattr(av.get_settings(), "firecrawl_api_key", "fc-key", raising=False)

    def post(url, json=None, headers=None, **kw):
        sent.append((url, json, headers))
        return sent.answer if isinstance(sent.answer, _Resp) else _Resp(200, sent.answer)
    sent = type("Sent", (list,), {})()
    sent.answer = _rounds(SEED, SERIES_A)
    monkeypatch.setattr(av.httpx, "post", post)
    return sent


def _run(payload):
    a = av.AviatoAdapter(0)
    p = a.validate_input("company.funding", payload)
    resp = a.execute("company.funding", p, None)
    return a, p, resp, a.classify("company.funding", resp)


def test_reads_the_whole_history_in_one_call(calls):
    _run({"domain": "https://www.Vegapay.tech/about"})
    url, body, headers = calls[-1]
    assert url == "https://api.firecrawl.dev/v2/scrape" and headers["Authorization"] == "Bearer fc-key"
    assert body == {"alexandria": {"provider": "aviato", "capability": "companies/funding-rounds",
                                   "options": {"website": "vegapay.tech", "perPage": 25, "page": 0}}}




def test_a_domain_aviato_does_not_hold_is_a_free_miss(calls):
    calls.answer = NOT_FOUND
    a, p, resp, outcome = _run({"domain": "nobody.example"})
    assert resp.status_code == 404 and outcome.kind == "no_match" and not outcome.billable
    assert a.cost("company.funding", p, resp) == (0, "estimated")


def test_an_accelerator_place_is_not_funding(calls):
    calls.answer = _rounds(ACCELERATOR)
    _, _, _, outcome = _run({"domain": "bosch.com"})
    assert outcome.kind == "no_match" and not outcome.billable and "no funding round" in outcome.detail
    calls.answer = _rounds(ACCELERATOR, SEED)
    a, _, resp, outcome = _run({"domain": "bosch.com"})
    assert outcome.kind == "succeeded" and [r["type"] for r in a.normalize("company.funding", resp)["funding_rounds"]] == ["Pre Seed"]




def test_more_rounds_than_a_page_says_so(calls):
    calls.answer = _rounds(SEED, total=30)
    a, _, resp, _ = _run({"domain": "vegapay.tech"})
    out = a.normalize("company.funding", resp)
    assert out["rounds_count"] == 30 and "the first 25 are here" in out["note"]


@pytest.mark.parametrize("answer, kind", [
    (_Resp(429, {"error": "slow down"}), "provider_rate_limited"),
    (_Resp(402, {"error": "no credits"}), "provider_error"),
    (_Resp(500, {"error": "boom"}), "provider_error"),
    ({"success": False, "error": "bad request"}, "provider_error"),
    (_alexandria({"creditsCost": 0, "data": {"unexpected": True}}), "provider_error"),
])
def test_failures_are_never_billed(calls, answer, kind):
    calls.answer = answer
    a, p, resp, outcome = _run({"domain": "vegapay.tech"})
    assert outcome.kind == kind and not outcome.billable


def test_a_timeout_is_not_billed(calls, monkeypatch):
    def hung(*a, **kw):
        raise av.httpx.ReadTimeout("no answer")
    monkeypatch.setattr(av.httpx, "post", hung)
    a, p, resp, outcome = _run({"domain": "vegapay.tech"})
    assert outcome.kind == "provider_timeout" and a.cost("company.funding", p, resp) == (0, "estimated")


@pytest.mark.parametrize("domain", ["", "vegapay", "  "])
def test_a_non_domain_is_refused_before_any_call(calls, domain):
    with pytest.raises(ApiError):
        av.AviatoAdapter(0).validate_input("company.funding", {"domain": domain})
    assert list(calls) == []


def test_the_key_never_reaches_the_result(calls):
    a, _, resp, _ = _run({"domain": "vegapay.tech"})
    assert "fc-key" not in repr(resp.payload) and "fc-key" not in repr(a.normalize("company.funding", resp))




def test_raw_output_drops_the_credit_count():
    from app.executor import RAW_COST_FIELDS
    assert RAW_COST_FIELDS["aviato"] == ("creditsCost",)


def test_sanity_rawproviderresponse_shape():
    r = RawProviderResponse(200, {"creditsCost": 0, "data": {"fundingRounds": []}, "_domain": "a.com"}, 1)
    assert av.AviatoAdapter(0).classify("company.funding", r).kind == "no_match"
