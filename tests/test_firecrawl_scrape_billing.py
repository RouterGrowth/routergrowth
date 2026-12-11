
from app.adapters.base import RawProviderResponse
from app.adapters.firecrawl import FirecrawlAdapter


def _classify(code, body):
    return FirecrawlAdapter.__new__(FirecrawlAdapter).classify("web.scrape", RawProviderResponse(code, body, 10))


def test_fetched_error_or_empty_page_is_a_billed_no_match():
    dead = _classify(200, {"success": True, "data": {"markdown": "Not Found", "metadata": {"statusCode": 404}}})
    assert dead.kind == "no_match" and dead.billable and "404" in dead.detail
    empty = _classify(200, {"success": True, "data": {"markdown": "  ", "metadata": {"statusCode": 200}}})
    assert empty.kind == "no_match" and empty.billable


def test_real_page_succeeds_and_failures_stay_free():
    ok = _classify(200, {"success": True, "data": {"markdown": "# Shop", "metadata": {"statusCode": 200}}})
    assert ok.kind == "succeeded" and ok.billable
    for code, body in ((408, {}), (429, {}), (500, {"error": "boom"}), (200, {"success": False, "error": "x"})):
        assert not _classify(code, body).billable, code
