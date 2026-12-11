
from app.adapters import dataforseo, firecrawl
from app import executor


class _Resp:
    def __init__(self, status_code, body=None, headers=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.content = b"x" if body is not None else b""
        self.text = text

    def json(self):
        return self._body


def _sequence(monkeypatch, module, responses):
    calls, sleeps = [], []
    monkeypatch.setattr(module.httpx, "post", lambda url, **kw: (calls.append(url), responses.pop(0))[1])
    monkeypatch.setattr(module.time, "sleep", lambda s: sleeps.append(s))
    return calls, sleeps


def test_firecrawl_retries_once_after_a_rate_limit(monkeypatch):
    ok = {"success": True, "data": {"markdown": "hello world " * 50, "metadata": {}}}
    calls, sleeps = _sequence(monkeypatch, firecrawl, [_Resp(429, {"error": "rate limit"}, {"Retry-After": "3"}),
                                                       _Resp(200, ok)])
    adapter = firecrawl.FirecrawlAdapter(price_micro=0)
    r = adapter.execute("web.scrape", {"url": "https://example.com/"}, None)
    assert r.status_code == 200
    assert len(calls) == 2
    assert sleeps == [3.0]


def test_firecrawl_gives_up_after_the_one_retry(monkeypatch):
    calls, sleeps = _sequence(monkeypatch, firecrawl, [_Resp(429, {"error": "rate limit"}),
                                                       _Resp(429, {"error": "rate limit"})])
    adapter = firecrawl.FirecrawlAdapter(price_micro=0)
    r = adapter.execute("web.scrape", {"url": "https://example.com/"}, None)
    assert r.status_code == 429 and len(calls) == 2 and sleeps == [firecrawl.RETRY_WAIT_S]
    assert adapter.classify("web.scrape", r).kind == "provider_rate_limited"


def test_firecrawl_retry_after_is_capped_and_tolerates_dates():
    assert firecrawl._retry_after(_Resp(429, headers={"Retry-After": "120"})) == firecrawl.RETRY_WAIT_MAX_S
    assert firecrawl._retry_after(_Resp(429, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})) == firecrawl.RETRY_WAIT_S
    assert firecrawl._retry_after(_Resp(429)) == firecrawl.RETRY_WAIT_S


def test_dataforseo_retries_task_level_rate_limits_once(monkeypatch):
    limited = {"status_code": 20000, "tasks": [{"status_code": 40202, "status_message": "Too many requests"}]}
    fine = {"status_code": 20000, "tasks": [{"status_code": 20000, "result": []}]}
    calls, sleeps = _sequence(monkeypatch, dataforseo, [_Resp(200, limited), _Resp(200, fine)])
    adapter = dataforseo.DataForSEOAdapter(price_micro=0)
    code, body = adapter._post("/serp/google/organic/live/advanced", {"keyword": "x"}, ("u", "p"))
    assert code == 200 and body == fine
    assert len(calls) == 2 and sleeps == [dataforseo.RETRY_WAIT_S]


def test_dataforseo_does_not_retry_a_real_error(monkeypatch):
    bad = {"status_code": 40501, "status_message": "Invalid Field"}
    calls, sleeps = _sequence(monkeypatch, dataforseo, [_Resp(200, bad)])
    adapter = dataforseo.DataForSEOAdapter(price_micro=0)
    code, body = adapter._post("/serp/google/organic/live/advanced", {"keyword": "x"}, ("u", "p"))
    assert body == bad and len(calls) == 1 and sleeps == []


def test_dataforseo_transient_covers_http_and_task_codes():
    assert dataforseo._transient(503, {})
    assert dataforseo._transient(200, {"status_code": 40209})
    assert dataforseo._transient(200, {"tasks": [{"status_code": 40210}]})
    assert not dataforseo._transient(200, {"tasks": [{"status_code": 20000}]})
    assert not dataforseo._transient(400, {"raw": "nope"})




def test_no_note_when_nothing_was_excluded_or_fallback_was_off():
    assert executor.excluded_fallbacks_note("web.search", "best_value", {}, None, ["dataforseo"]) == ""
    assert executor.excluded_fallbacks_note("web.search", "best_value", {}, 1_000_000, ["dataforseo"]) == ""
    assert executor.excluded_fallbacks_note("web.search", "best_value", {"allow_fallback": False}, 4_000, ["dataforseo"]) == ""
    assert executor.excluded_fallbacks_note("web.search", "best_value", {"provider": "dataforseo"}, 4_000, ["dataforseo"]) == ""




def test_fallback_off_contact_find_miss_gets_the_hint_and_other_pins_do_not():
    note = executor.excluded_fallbacks_note("contact.find", "best_value", {"allow_fallback": False}, None, ["icypeas"])
    assert "allow_fallback=false" in note and "max_cost $" not in note.split(",")[0]
    assert executor.excluded_fallbacks_note("web.search", "best_value", {"provider": "dataforseo"}, 4_000, ["dataforseo"]) == ""
