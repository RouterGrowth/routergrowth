
import importlib


class _Resp:
    def __init__(self, status_code, body):
        self.status_code, self._body, self.content, self.text = status_code, body, b"x", ""

    def json(self):
        return self._body


def _smoke(monkeypatch, credits, answers):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("RB2B_API_KEY", "rb2b-platform-key")
    importlib.import_module("app.config").get_settings.cache_clear()
    smoke = importlib.import_module("app.smoke.rb2b")
    ep = importlib.import_module("app.adapters.endpoint")
    calls, balance = [], iter(credits)

    def send(method, url, **kw):
        calls.append(url)
        if url.endswith("/credits"):
            return _Resp(200, {"credits_remaining": next(balance)})
        return answers(url)
    monkeypatch.setattr(ep, "send", send)
    monkeypatch.setattr(smoke, "send", send)
    monkeypatch.setattr(smoke.time, "sleep", lambda s: None)
    return smoke, calls


def test_malformed_ip_is_refused_before_any_rb2b_call(client, monkeypatch, capsys):
    smoke, calls = _smoke(monkeypatch, [294, 294], lambda url: _Resp(400, {"error": "invalid ip_address"}))
    assert smoke.main(["YOUR_VISITOR_IP"]) == 1
    out = capsys.readouterr().out
    assert out.count("refused before the call") == 2 and "no hashed email" not in out
    assert all(u.endswith("/credits") for u in calls)
    assert "credits after: 294.0 (spent 0;" in out
    importlib.import_module("app.config").get_settings.cache_clear()


def test_a_billed_call_waits_for_the_delayed_balance(client, monkeypatch, capsys):
    def answers(url):
        if url.endswith("/ip_to_company"):
            return _Resp(200, {"results": [{"domain": "isagenix.com", "percentage": "0.1104"}]})
        return _Resp(404, {"results": []})
    smoke, calls = _smoke(monkeypatch, [294, 294, 294, 293], answers)
    assert smoke.main(["1.2.3.4"]) == 0
    out = capsys.readouterr().out
    assert "credits before: 294" in out and out.count("checking again") == 2
    assert "credits after: 293.0 (spent 1; 1 call(s) returned data, misses are free)" in out
    assert "no hashed email on this IP" in out
    importlib.import_module("app.config").get_settings.cache_clear()
