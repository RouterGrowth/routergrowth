
import importlib
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.catalog import PROVIDERS, is_listed, provider_status

PZ = importlib.import_module("app.adapters.postiz")
KEYED = PZ.keyed
KV = importlib.import_module("app.keyvault")
Err = importlib.import_module("app.errors").ApiError

ORG = "org_ABC123xyz"
MASTER = "m" * 48
KEY = "pz0123456789abcdef0123456789abcdefWXYZ"
BASE = "https://api.postiz.com/public/v1"
X = {"id": "cm4ean69r0003w8w1cdomox9n", "name": "Acme", "identifier": "x", "picture": "https://uploads.postiz.com/a.jpg",
     "disabled": False, "profile": "acmehq", "customer": {"id": "c1", "name": "Acme Inc"}}
LI = {"id": "cm4linkedin0001", "name": "Jane Doe", "identifier": "linkedin", "picture": "", "disabled": False, "profile": "janedoe"}
RD = {"id": "cm4reddit00001", "name": "u/acme", "identifier": "reddit", "picture": "", "disabled": False, "profile": "acme"}
OFF = {"id": "cm4threads0001", "name": "Acme Threads", "identifier": "threads", "picture": "", "disabled": True, "profile": "acme.t"}
SOON = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%dT09:00:00Z")


class _Store:
    def __init__(self):
        self.rows, self.sealed = {}, {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None
    def keep_key(self, ext, api_key):
        self.sealed[ext] = KV.seal(api_key, f"{ORG}|postiz|{ext}")
        return KV.hint(api_key)
    def key(self, ext):
        return KEYED.Secret(KV.unseal(self.sealed[ext], f"{ORG}|postiz|{ext}")) if ext in self.sealed else None
    def drop_key(self, ext): return self.sealed.pop(ext, None) is not None


class _R:
    def __init__(self, code, body):
        self.status_code, self._b, self.content, self.text = code, body, b"x", json.dumps(body)
    def json(self): return self._b


@pytest.fixture
def api(monkeypatch):
    s = KV.get_settings()
    monkeypatch.setattr(s, "provider_keys_secret", MASTER)
    monkeypatch.setattr(s, "provider_keys_secret_old", "")
    monkeypatch.setattr(s, "postiz_base_url", BASE)
    seen, answers = [], {("GET", "/integrations"): (200, [X, LI, RD, OFF])}

    def fake(method, url, **kw):
        assert url.startswith(BASE + "/")
        request = httpx.Request(method, url)
        next(kw["auth"].auth_flow(request))
        seen.append({"method": method, "path": url[len(BASE):], "json": kw.get("json"), "params": kw.get("params"),
                     "headers": kw.get("headers") or {}, "authorization": request.headers.get("Authorization")})
        answer = answers.get((method, url[len(BASE):]), (404, {"statusCode": 404, "message": "Not Found"}))
        return _R(*(answer(kw) if callable(answer) else answer))
    monkeypatch.setattr(KEYED, "send", fake)
    return type("A", (), {"seen": seen, "answers": answers})


def _adapter(connected=True):
    a = PZ.PostizAdapter(0)
    store = _Store()
    if connected:
        store.put(PZ.KIND, "main", "kc_1", {"status": "OK", "team": "Acme", "key_hint": KEY[-4:],
                                            "connected_at": "2026-12-10T10:00:00Z"})
        store.keep_key("kc_1", KEY)
    a.context = {"organization_id": ORG, "resources": store}
    return a


def _run(a, cap, payload):
    p = a.validate_input(cap, payload)
    resp = a.execute(cap, p, None)
    outcome = a.classify(cap, resp)
    return outcome, (a.normalize(cap, resp) if outcome.kind in ("succeeded", "no_match") else None), resp


def _posted(api):
    return [c for c in api.seen if (c["method"], c["path"]) == ("POST", "/posts")]


def test_the_key_rides_bare_with_no_bearer_prefix(api):
    api.answers[("GET", "/is-connected")] = (200, {"connected": True})
    api.answers[("GET", "/me")] = (200, {"organization": {"id": "org_9", "name": "Acme Social"}, "user": None})
    assert PZ.PostizAdapter.probe(KEYED.Secret(KEY)) == (200, {"team": "Acme Social", "team_id": "org_9"})
    assert {c["authorization"] for c in api.seen} == {KEY}
    assert all("Authorization" not in c["headers"] for c in api.seen)
    api.answers[("GET", "/me")] = (500, {})
    assert PZ.PostizAdapter.probe(KEYED.Secret(KEY)) == (200, {"team": "", "team_id": ""})
    api.answers[("GET", "/is-connected")] = (401, {})
    assert PZ.PostizAdapter.probe(KEYED.Secret("wrong")) == (401, {})
    api.answers[("GET", "/is-connected")] = (200, {"connected": False})
    assert PZ.PostizAdapter.probe(KEYED.Secret("wrong"))[0] == 401


def test_connecting_issues_a_paste_link_and_never_takes_a_key(api):
    a = _adapter(connected=False)
    outcome, out, _ = _run(a, "postiz.account", {"name": "Main", "api_key": KEY})
    assert outcome.kind == "succeeded" and out["status"] == "PENDING" and "/connect/key/" in out["connect_url"]
    assert KEYED.read_token(out["connect_url"].rsplit("/", 1)[1])["provider"] == "postiz"
    assert KEY not in json.dumps(out) and not api.seen and not a.context["resources"].sealed
    outcome, _, _ = _run(a, "postiz.channels", {})
    assert outcome.kind == "provider_error" and "postiz.account" in outcome.detail and not api.seen
    with pytest.raises(Err) as e:
        _adapter(connected=False).validate_input("postiz.channels", {})
    assert "postiz.account" in e.value.message


def test_channels_lists_what_is_connected_in_postiz(api):
    outcome, out, _ = _run(_adapter(), "postiz.channels", {})
    assert outcome.kind == "succeeded" and out["count"] == 4 and out["account"] == "main"
    assert out["channels"][0] == {"channel_id": X["id"], "platform": "x", "name": "Acme", "handle": "acmehq",
                                  "picture": X["picture"], "disabled": False, "customer": "Acme Inc"}
    assert api.seen[0]["authorization"] == KEY and KEY not in json.dumps(out)
    outcome, out, _ = _run(_adapter(), "postiz.channels", {"platform": "LinkedIn"})
    assert [c["handle"] for c in out["channels"]] == ["janedoe"]
    api.answers[("GET", "/integrations")] = (200, [])
    assert _run(_adapter(), "postiz.channels", {})[0].kind == "no_match"


def test_posts_reads_a_window_and_filters_by_state(api):
    api.answers[("GET", "/posts")] = (200, {"posts": [
        {"id": "p2", "content": "later", "publishDate": "2026-12-12T09:00:00.000Z", "releaseURL": None, "state": "QUEUE",
         "error": None, "integration": {"id": X["id"], "providerIdentifier": "x", "name": "Acme"}},
        {"id": "p1", "content": "out", "publishDate": "2026-12-09T09:00:00.000Z", "releaseURL": "https://x.com/acmehq/status/1",
         "state": "PUBLISHED", "error": None, "integration": {"id": X["id"], "providerIdentifier": "x", "name": "Acme"}}]})
    outcome, out, _ = _run(_adapter(), "postiz.posts", {"start": "2026-12-01", "end": "2026-12-31T00:00:00+01:00"})
    assert outcome.kind == "succeeded" and [p["post_id"] for p in out["posts"]] == ["p1", "p2"]
    assert api.seen[-1]["params"] == {"startDate": "2026-12-01T00:00:00.000Z", "endDate": "2026-12-30T23:00:00.000Z"}
    assert out["posts"][0]["url"].endswith("/status/1") and out["posts"][0]["state"] == "published" and out["posts"][1]["url"] == ""
    outcome, out, _ = _run(_adapter(), "postiz.posts", {"state": "queue"})
    assert [p["post_id"] for p in out["posts"]] == ["p2"]
    assert _run(_adapter(), "postiz.posts", {"state": "error"})[0].kind == "no_match"
    for bad in ({"start": "yesterday"}, {"start": "2026-12-10", "end": "2026-12-01"}, {"start": "2024-01-01", "end": "2026-12-01"},
                {"state": "sent"}, {"limit": 0}):
        with pytest.raises(Err):
            _adapter().validate_input("postiz.posts", bad)


def test_analytics_reads_a_channel_or_a_post(api):
    series = [{"label": "Followers", "data": [{"total": "1250", "date": "2026-12-01"}], "percentageChange": 2.4}]
    api.answers[("GET", f"/analytics/{X['id']}")] = (200, series)
    api.answers[("GET", "/analytics/post/p1")] = (200, [])
    outcome, out, _ = _run(_adapter(), "postiz.analytics", {"channel_id": X["id"], "days": 7})
    assert outcome.kind == "succeeded" and api.seen[-1]["params"] == {"date": 7}
    assert out["metrics"] == [{"metric": "Followers", "percentage_change": 2.4, "points": [{"date": "2026-12-01", "total": "1250"}]}]
    assert _run(_adapter(), "postiz.analytics", {"post_id": "p1"})[0].kind == "no_match"
    for bad in ({}, {"channel_id": "a", "post_id": "b"}, {"channel_id": "../posts"}, {"post_id": "a/b"}, {"channel_id": "a", "days": 0}):
        with pytest.raises(Err):
            _adapter().validate_input("postiz.analytics", bad)


def test_a_post_is_a_draft_unless_asked_otherwise(api):
    api.answers[("POST", "/posts")] = (201, [{"postId": "post_1", "integration": X["id"]}])
    outcome, out, _ = _run(_adapter(), "postiz.post", {"channels": ["@AcmeHQ"], "text": "Hello"})
    assert outcome.kind == "succeeded" and out["mode"] == "draft" and out["published"] is False
    assert "nothing was published" in out["note"]
    assert out["posts"] == [{"post_id": "post_1", "channel_id": X["id"], "platform": "x", "channel": "Acme"}]
    sent = _posted(api)[0]["json"]
    assert sent["type"] == "draft" and sent["shortLink"] is False and sent["tags"] == []
    assert sent["posts"] == [{"integration": {"id": X["id"]}, "value": [{"content": "Hello", "image": []}],
                              "settings": {"__type": "x", "who_can_reply_post": "everyone"}}]


def test_a_scheduled_thread_goes_to_each_channel_with_its_settings_and_media(api):
    api.answers[("POST", "/upload-from-url")] = (201, {"id": "m1", "path": "https://uploads.postiz.com/card.png", "status": "ready"})
    api.answers[("POST", "/posts")] = (200, [{"postId": "a", "integration": X["id"]}, {"postId": "b", "integration": LI["id"]}])
    outcome, out, _ = _run(_adapter(), "postiz.post", {
        "channels": [X["id"], "linkedin", X["id"]], "thread": ["One", "Two"], "mode": "schedule", "date": SOON,
        "media_urls": ["https://cdn.example.com/card.png"],
        "settings": {"X": {"who_can_reply_post": "following", "__type": "reddit"}, LI["id"]: {"post_as_images_carousel": True}}})
    assert outcome.kind == "succeeded" and out["count"] == 2 and out["media"] == 1 and "Scheduled" in out["note"]
    assert [c["path"] for c in api.seen] == ["/integrations", "/upload-from-url", "/posts"]
    assert api.seen[1]["json"] == {"url": "https://cdn.example.com/card.png"}
    sent = _posted(api)[0]["json"]
    assert sent["type"] == "schedule" and sent["date"] == SOON.replace("Z", ".000Z")
    image = [{"id": "m1", "path": "https://uploads.postiz.com/card.png"}]
    assert [p["integration"]["id"] for p in sent["posts"]] == [X["id"], LI["id"]]
    assert sent["posts"][0]["value"] == [{"content": "One", "image": image}, {"content": "Two", "image": []}]
    assert sent["posts"][0]["settings"] == {"__type": "x", "who_can_reply_post": "following"}
    assert sent["posts"][1]["settings"] == {"__type": "linkedin", "post_as_images_carousel": True}


def test_nothing_is_posted_when_a_channel_a_setting_or_a_file_is_wrong(api):
    api.answers[("POST", "/posts")] = (200, [{"postId": "a", "integration": X["id"]}])
    a = _adapter()
    outcome, _, _ = _run(a, "postiz.post", {"channels": ["nobody"], "text": "Hi", "mode": "now"})
    assert outcome.kind == "provider_error" and 'no channel "nobody"' in outcome.detail and X["id"] in outcome.detail
    outcome, _, _ = _run(a, "postiz.post", {"channels": ["acme"], "text": "Hi", "mode": "now"})
    assert outcome.kind == "provider_error" and "matches 2 channels" in outcome.detail
    outcome, _, _ = _run(a, "postiz.post", {"channels": ["threads"], "text": "Hi", "mode": "now"})
    assert outcome.kind == "provider_error" and "disabled in Postiz" in outcome.detail
    outcome, _, _ = _run(a, "postiz.post", {"channels": [RD["id"]], "text": "Hi", "mode": "now"})
    assert outcome.kind == "provider_error" and "settings.reddit" in outcome.detail and "Nothing was posted" in outcome.detail
    api.answers[("POST", "/upload-from-url")] = (400, {"statusCode": 400, "message": ["url must be public"]})
    outcome, _, _ = _run(a, "postiz.post", {"channels": ["x"], "text": "Hi", "mode": "now", "media_urls": ["https://cdn.example.com/a.pdf"]})
    assert outcome.kind == "provider_error" and "url must be public" in outcome.detail and "Nothing was posted" in outcome.detail
    assert not _posted(api)
    reddit = {"subreddit": [{"value": {"subreddit": "saas", "title": "Hi there", "type": "self", "url": "", "is_flair_required": False}}]}
    api.answers[("POST", "/posts")] = (200, [{"postId": "r", "integration": RD["id"]}])
    outcome, out, _ = _run(a, "postiz.post", {"channels": [RD["id"]], "text": "Hi", "mode": "now", "settings": {"reddit": reddit}})
    assert outcome.kind == "succeeded" and out["published"] is True
    assert _posted(api)[0]["json"]["posts"][0]["settings"] == {"__type": "reddit", **reddit}


def test_post_input_is_checked_before_anything_runs(api):
    ok = {"channels": ["x"], "text": "Hi"}
    for bad in ({"text": "Hi"}, {"channels": []}, {"channels": ["x"]}, {**ok, "thread": ["a"]}, {"channels": ["x"], "thread": ["a", ""]},
                {**ok, "mode": "publish"}, {**ok, "mode": "schedule"}, {**ok, "mode": "schedule", "date": "2020-01-01T00:00:00Z"},
                {**ok, "mode": "schedule", "date": "2027-01-01T09:00:00"},
                {**ok, "media_urls": ["http://cdn.example.com/a.png"]}, {**ok, "media_urls": ["https://a.b/c"] * 11},
                {**ok, "settings": []}, {**ok, "settings": {"x": "everyone"}}, {**ok, "short_links": "yes"},
                {"channels": ["x"] * 0 + [f"c{i}" for i in range(21)], "text": "Hi"}, {"channels": ["x"], "text": "a" * 20_001}):
        with pytest.raises(Err):
            _adapter().validate_input("postiz.post", bad)
    assert not api.seen


def test_a_lost_answer_to_a_post_is_not_called_safe_to_resend(api):
    def boom(kw):
        raise httpx.ReadTimeout("slow")
    api.answers[("POST", "/posts")] = boom
    outcome, _, _ = _run(_adapter(), "postiz.post", {"channels": ["x"], "text": "Hi", "mode": "now"})
    assert outcome.kind == "provider_timeout" and "may or may not" in outcome.detail and "safe" not in outcome.detail
    api.answers[("POST", "/posts")] = (200, [])
    outcome, _, _ = _run(_adapter(), "postiz.post", {"channels": ["x"], "text": "Hi", "mode": "now"})
    assert outcome.kind == "provider_error" and "named no post" in outcome.detail


def test_a_rotated_key_marks_the_connection(api):
    api.answers[("GET", "/integrations")] = (401, {"statusCode": 401, "message": "Unauthorized"})
    a = _adapter()
    outcome, _, _ = _run(a, "postiz.channels", {})
    assert outcome.kind == "provider_error" and "postiz.account" in outcome.detail and KEY not in outcome.detail
    assert a.context["resources"].get(PZ.KIND, "main")["meta"]["status"] == "REVOKED"


def test_the_rate_limit_and_postiz_own_words_reach_the_caller(api):
    api.answers[("POST", "/posts")] = (429, {"statusCode": 429, "message": "ThrottlerException: Too Many Requests"})
    outcome, _, _ = _run(_adapter(), "postiz.post", {"channels": ["x"], "text": "Hi"})
    assert outcome.kind == "provider_rate_limited" and "Too Many Requests" in outcome.detail
    api.answers[("POST", "/posts")] = (400, {"statusCode": 400, "message": ["date must be a valid ISO 8601 date string"]})
    outcome, _, _ = _run(_adapter(), "postiz.post", {"channels": ["x"], "text": "Hi"})
    assert outcome.kind == "provider_error" and "date must be a valid" in outcome.detail


def test_the_adapter_deletes_and_disconnects_nothing(api):
    a = _adapter()
    row = a.context["resources"].get(PZ.KIND, "main")
    a._active({"account_id": "kc_1", "_name": "main"})
    for method, path in (("DELETE", "/posts/p1"), ("DELETE", f"/integrations/{X['id']}"), ("POST", "/integrations/connect"),
                         ("PUT", "/posts/p1/status"), ("POST", "/upload"), ("GET", "/analytics/../posts"),
                         ("POST", f"/analytics/{X['id']}")):
        with pytest.raises(Err):
            a.call(row, method, path)
    assert not api.seen and not [m for m, _ in PZ.ALLOWED if m not in ("GET", "POST")]


def test_wired_by_name_and_unlisted():
    assert PROVIDERS["postiz"]["account"] == "active" and provider_status("postiz") in ("live", "ready")
    assert set(PROVIDERS["postiz"]["capabilities"]) == set(PZ.ENDPOINTS) == set(PZ.PRICING)
    for cap in PZ.ENDPOINTS:
        assert not is_listed(cap) and PZ.PRICING[cap] == {"base": 0, "per_result": 0}
    assert PZ.VERIFIED == set()
    loops = importlib.import_module("app.loops")
    assert "postiz.post" in loops.DRAFTED and "postiz.account" in loops.REFUSED
    credentialed = importlib.import_module("app.adapters").LIVE_ADAPTERS["postiz"][2]
    S = type("S", (), {})
    for value, on in (("", False), ("short", False), ("k" * 32, True)):
        s = S()
        s.provider_keys_secret = value
        assert credentialed(s) is on


def test_the_paste_page_says_what_the_key_will_do_and_stores_it_sealed(monkeypatch, request):
    monkeypatch.setenv("PROVIDER_KEYS_SECRET", MASTER)
    monkeypatch.setenv("PUBLIC_API_URL", "http://testserver")
    client = request.getfixturevalue("client")
    code = client.post("/v1/auth/request-code", json={"email": "owner@example.com"}).json()["dev_code"]
    assert client.post("/v1/auth/verify-code", json={"email": "owner@example.com", "code": code,
                                                     "organization_name": "Acme GTM"}).status_code == 200
    m = {name: importlib.import_module(f"app.{name}") for name in ("db", "models", "executor")}
    pz = importlib.import_module("app.adapters.postiz")
    seen = []

    def fake(method, url, **kw):
        req = httpx.Request(method, url)
        next(kw["auth"].auth_flow(req))
        seen.append((method, url.rsplit("/", 1)[1], req.headers.get("Authorization")))
        return _R(200, {"connected": True} if url.endswith("/is-connected") else {"organization": {"id": "o1", "name": "Acme Social"}})
    monkeypatch.setattr(pz.keyed, "send", fake)
    db = m["db"].SessionLocal()
    try:
        org = db.query(m["models"].Organization).filter(m["models"].Organization.name.like("Acme%")).one().id
        a = pz.PostizAdapter(0)
        a.context = {"organization_id": org, "resources": m["executor"].ResourceStore(db, org, "postiz")}
        out = a.normalize("postiz.account", a.execute("postiz.account", a.validate_input("postiz.account", {"name": "main"}), None))
        path = out["connect_url"].replace("http://testserver", "")
    finally:
        db.close()
    r = client.get(path)
    assert r.status_code == 200 and "read and schedule posts on your Postiz account" in r.text and "Acme GTM" in r.text
    r = client.post(path, data={"api_key": KEY})
    assert r.status_code == 200 and "Postiz is connected" in r.text and "can now read and schedule posts on" in r.text
    assert KEY not in r.text and seen == [("GET", "is-connected", KEY), ("GET", "me", KEY)]
    db = m["db"].SessionLocal()
    try:
        row = db.query(m["models"].OrganizationResource).filter_by(organization_id=org, provider="postiz", name="main").one()
        keys = db.query(m["models"].ProviderKey).filter_by(organization_id=org).all()
        assert row.meta["status"] == "OK" and row.meta["team"] == "Acme Social" and row.meta["key_hint"] == "WXYZ"
        assert len(keys) == 1 and KEY not in keys[0].sealed
    finally:
        db.close()
        importlib.import_module("app.config").get_settings.cache_clear()
