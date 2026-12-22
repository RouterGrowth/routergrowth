import importlib
import json

import httpx
import pytest

from app.catalog import PROVIDERS, is_listed, provider_status

OR = importlib.import_module("app.adapters.oriane")
KEYED = OR.keyed
KV = importlib.import_module("app.keyvault")
Err = importlib.import_module("app.errors").ApiError

ORG = "org_ABC123xyz"
MASTER = "m" * 48
KEY = "or0123456789abcdef0123456789abcdefWXYZ"
BASE = "https://connect.oriane.xyz/rest"
META = {"requestId": "req_0000000000000000000000000000", "executionTime": 17, "timestamp": 1797716385648}
WORKSPACE = {"data": {"id": "wsp_000000000000000000000000000a", "name": "Acme Studio"}, "metadata": META}
REEL = {"id": "cnt_000000000000000000000000000a", "matchedQueries": ["spoken", "caption"], "platform": "instagram",
        "profileId": "prf_000000000000000000000000000a", "profileHandle": "acme.coffee", "profileDisplayName": "Acme Coffee",
        "format": "video", "platformType": "reel", "title": None, "caption": "Our new cold brew #coldbrew",
        "thumbnailMediaId": "med_000000000000000000000000000a",
        "thumbnailMediaUrl": "https://social-catalog-static.oriane.xyz/oriane-contents/instagram/C_abc123/thumbnail.webp",
        "publishedAt": "2026-12-18T21:39:46.429Z", "viewsCount": 12000, "likesCount": 1200, "sharesCount": 120,
        "commentsCount": 12, "interactionsCount": 1332, "profileFollowersCount": 42000, "mediaCount": 1,
        "hashtags": ["#coldbrew"], "mentions": None, "platformId": "C_abc123", "profilePlatformId": "10203040506",
        "profilePictureUrl": "https://social-catalog-static.oriane.xyz/oriane-handles/instagram/acme.coffee/pfp.webp",
        "media": None}
PHOTO = {**REEL, "id": "cnt_000000000000000000000000000b", "platform": "tiktok", "format": "carousel",
         "platformType": "photo", "platformId": "7400000000000000000", "matchedQueries": ["on_screen"]}
CREATOR = {"id": "prf_000000000000000000000000000b", "platform": "tiktok", "handle": "jane.brews", "displayName": "Jane Doe",
           "followersCount": 58000, "platformId": "6800000000000000000",
           "profilePictureUrl": "https://social-catalog-static.oriane.xyz/oriane-handles/tiktok/jane.brews/pfp.webp"}


def _page(results, total, code=200):
    return code, {"data": {"results": results, "aggregations": None},
                  "metadata": {**META, "creditsConsumed": 2 * len(results),
                               "pagination": {"offset": 0, "limit": 10, "totalCount": total}}}


def _refusal(code, operation, error, message):
    return code, {"error": {"id": "err_0000000000000000000000000000", "operation": operation, "code": error,
                            "message": message, "context": {}}, "metadata": META}


class _Store:
    def __init__(self):
        self.rows, self.sealed = {}, {}
    def get(self, kind, name): return self.rows.get((kind, name))
    def find_by_external_id(self, kind, ext): return next((v for (k, _), v in self.rows.items() if k == kind and v["external_id"] == ext), None)
    def put(self, kind, name, external_id, meta=None): self.rows[(kind, name)] = {"external_id": external_id, "meta": meta or {}, "name": name}
    def list(self, kind): return [v for (k, _), v in self.rows.items() if k == kind]
    def remove(self, kind, name): return self.rows.pop((kind, name), None) is not None
    def keep_key(self, ext, api_key):
        self.sealed[ext] = KV.seal(api_key, f"{ORG}|oriane|{ext}")
        return KV.hint(api_key)
    def key(self, ext):
        return KEYED.Secret(KV.unseal(self.sealed[ext], f"{ORG}|oriane|{ext}")) if ext in self.sealed else None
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
    monkeypatch.setattr(s, "oriane_base_url", BASE)
    seen, answers = [], {("GET", "/workspace"): (200, WORKSPACE), ("POST", "/contents/search"): _page([REEL, PHOTO], 2),
                         ("POST", "/profiles/search"): _page([CREATOR], 1)}

    def fake(method, url, **kw):
        assert url.startswith(BASE + "/")
        request = httpx.Request(method, url)
        next(kw["auth"].auth_flow(request))
        seen.append({"method": method, "path": url[len(BASE):], "json": kw.get("json"), "params": kw.get("params"),
                     "authorization": request.headers.get("Authorization")})
        answer = answers.get((method, url[len(BASE):]), _refusal(404, "ROUTE", "NOT_FOUND", "Not found."))
        return _R(*(answer(kw) if callable(answer) else answer))
    monkeypatch.setattr(KEYED, "send", fake)
    return type("A", (), {"seen": seen, "answers": answers})


def _adapter(connected=True):
    a = OR.OrianeAdapter(0)
    store = _Store()
    if connected:
        store.put(OR.KIND, "main", "kc_1", {"status": "OK", "team": "Acme Studio", "key_hint": KEY[-4:],
                                            "connected_at": "2026-12-21T10:00:00Z"})
        store.keep_key("kc_1", KEY)
    a.context = {"organization_id": ORG, "resources": store}
    return a


def _run(a, cap, payload):
    p = a.validate_input(cap, payload)
    resp = a.execute(cap, p, None)
    outcome = a.classify(cap, resp)
    return outcome, (a.normalize(cap, resp) if outcome.kind in ("succeeded", "no_match") else None), resp


def test_the_key_rides_as_a_bearer_token_and_names_the_workspace(api):
    assert OR.OrianeAdapter.probe(KEYED.Secret(KEY)) == (200, {"team": "Acme Studio", "team_id": "wsp_000000000000000000000000000a"})
    assert api.seen[0]["authorization"] == f"Bearer {KEY}" and api.seen[0]["path"] == "/workspace"
    api.answers[("GET", "/workspace")] = _refusal(401, "AUTHENTICATION", "UNAUTHORIZED", "Authorization failed.")
    assert OR.OrianeAdapter.probe(KEYED.Secret("wrong")) == (401, {})


def test_connecting_issues_a_paste_link_and_never_takes_a_key(api):
    a = _adapter(connected=False)
    outcome, out, _ = _run(a, "oriane.account", {"name": "Main", "api_key": KEY})
    assert outcome.kind == "succeeded" and out["status"] == "PENDING" and "/connect/key/" in out["connect_url"]
    assert KEYED.read_token(out["connect_url"].rsplit("/", 1)[1])["provider"] == "oriane"
    assert KEY not in json.dumps(out) and not api.seen and not a.context["resources"].sealed
    with pytest.raises(Err) as e:
        _adapter(connected=False).validate_input("oriane.contents", {"query": "cold brew"})
    assert "oriane.account" in e.value.message


def test_a_content_search_asks_every_angle_with_the_shared_filters(api):
    outcome, out, _ = _run(_adapter(), "oriane.contents", {
        "query": "cold brew", "platform": "Instagram", "handle": "@acme.coffee", "min_views": 10000,
        "published_after": "2026-12-01", "sort": "views", "limit": 5})
    call = api.seen[-1]
    shared = {"platform": {"includes": ["instagram"]}, "profileHandle": {"exactMatch": {"values": ["acme.coffee"]}},
              "viewsCount": {"min": 10000}, "publishedAt": {"after": "2026-12-01"}}
    phrase = {"includesExactly": {"values": ["cold brew"]}}
    assert call["json"] == {"operator": "or", "queries": [
        {"name": "spoken", "operator": "and", "filters": {**shared, "transcript": phrase}},
        {"name": "on_screen", "operator": "and", "filters": {**shared, "onScreenText": phrase}},
        {"name": "caption", "operator": "and", "filters": {**shared, "caption": phrase}}]}
    assert call["params"] == {"projection": "basic", "limit": 5, "sort": "viewsCount:desc"}
    assert call["authorization"] == f"Bearer {KEY}"
    assert outcome.kind == "succeeded" and out["account"] == "main" and out["count"] == 2 and out["total"] == 2
    reel, photo = out["contents"]
    assert reel == {"content_id": REEL["id"], "platform": "instagram", "type": "reel",
                    "url": "https://www.instagram.com/p/C_abc123/", "handle": "acme.coffee", "author": "Acme Coffee",
                    "author_followers": 42000, "title": "", "caption": "Our new cold brew #coldbrew", "hashtags": ["#coldbrew"],
                    "published_at": "2026-12-18T21:39:46.429Z", "views": 12000, "likes": 1200, "comments": 12, "shares": 120,
                    "thumbnail_url": REEL["thumbnailMediaUrl"], "matched": ["spoken", "caption"]}
    assert photo["url"] == "https://www.tiktok.com/@acme.coffee/photo/7400000000000000000" and photo["matched"] == ["on_screen"]


def test_a_partial_page_is_an_answer_and_an_empty_one_a_miss(api):
    api.answers[("POST", "/contents/search")] = _page([REEL], 340, code=206)
    outcome, out, _ = _run(_adapter(), "oriane.contents", {"query": "cold brew"})
    assert outcome.kind == "succeeded" and out["count"] == 1 and out["total"] == 340
    assert api.seen[-1]["params"] == {"projection": "basic", "limit": 10, "sort": "publishedAt:desc"}
    phrase = {"includesExactly": {"values": ["cold brew"]}}
    assert [q["filters"] for q in api.seen[-1]["json"]["queries"]] == [
        {"transcript": phrase}, {"onScreenText": phrase}, {"caption": phrase}]
    api.answers[("POST", "/contents/search")] = _page([], 0)
    outcome, out, _ = _run(_adapter(), "oriane.contents", {"query": "cold brew"})
    assert outcome.kind == "no_match" and out["contents"] == [] and out["total"] == 0


def test_a_profile_search_reads_bio_and_name_or_one_handle(api):
    outcome, out, _ = _run(_adapter(), "oriane.profiles", {"query": "coffee roaster", "platform": "tiktok",
                                                           "min_followers": 10000, "max_followers": 100000})
    shared = {"platform": {"includes": ["tiktok"]}, "followersCount": {"min": 10000, "max": 100000}}
    phrase = {"includesExactly": {"values": ["coffee roaster"]}}
    assert api.seen[-1]["json"] == {"operator": "or", "queries": [
        {"operator": "and", "filters": {**shared, "bio": phrase}},
        {"operator": "and", "filters": {**shared, "displayName": phrase}}]}
    assert api.seen[-1]["params"] == {"projection": "basic", "limit": 10, "sort": "followersCount:desc"}
    assert outcome.kind == "succeeded" and out["profiles"] == [{
        "profile_id": CREATOR["id"], "platform": "tiktok", "handle": "jane.brews", "name": "Jane Doe", "followers": 58000,
        "url": "https://www.tiktok.com/@jane.brews", "picture_url": CREATOR["profilePictureUrl"]}]
    _run(_adapter(), "oriane.profiles", {"handle": "@jane.brews", "platform": "tiktok"})
    assert api.seen[-1]["json"] == {"operator": "and", "filters": {"platform": {"includes": ["tiktok"]},
                                                                   "handle": {"exactMatch": {"values": ["jane.brews"]}}}}


@pytest.mark.parametrize("cap,bad", [
    ("oriane.contents", {}),
    ("oriane.contents", {"query": "  "}),
    ("oriane.contents", {"query": "x" * 201}),
    ("oriane.contents", {"query": "cold brew", "platform": "x"}),
    ("oriane.contents", {"query": "cold brew", "sort": "random"}),
    ("oriane.contents", {"query": "cold brew", "limit": 101}),
    ("oriane.contents", {"query": "cold brew", "min_views": -1}),
    ("oriane.contents", {"query": "cold brew", "published_after": "last week"}),
    ("oriane.profiles", {}),
    ("oriane.profiles", {"query": "coffee", "min_followers": "many"}),
])
def test_bad_input_is_refused_before_any_call(api, cap, bad):
    with pytest.raises(Err):
        _adapter().validate_input(cap, bad)
    assert not api.seen


def test_oriane_refusals_read_as_what_they_are(api):
    api.answers[("POST", "/contents/search")] = _refusal(402, "SEARCH_CONTENTS", "NOT_ENOUGH_CREDITS",
                                                         "The wallet does not have enough credits.")
    outcome, _, _ = _run(_adapter(), "oriane.contents", {"query": "cold brew"})
    assert outcome.kind == "provider_error" and "not have enough credits" in outcome.detail and "Add credits" in outcome.detail
    api.answers[("POST", "/contents/search")] = _refusal(400, "SEARCH_CONTENTS", "QUERY_SIZE_EXCEEDED", "The query is too large.")
    outcome, _, _ = _run(_adapter(), "oriane.contents", {"query": "cold brew"})
    assert outcome.kind == "provider_error" and "The query is too large." in outcome.detail
    api.answers[("POST", "/contents/search")] = _refusal(429, "SEARCH_CONTENTS", "TOO_MANY_REQUESTS", "Slow down.")
    assert _run(_adapter(), "oriane.contents", {"query": "cold brew"})[0].kind == "provider_rate_limited"

    def slow(kw):
        raise httpx.ReadTimeout("slow")
    api.answers[("POST", "/profiles/search")] = slow
    assert _run(_adapter(), "oriane.profiles", {"query": "coffee"})[0].kind == "provider_timeout"


def test_a_rotated_key_marks_the_connection(api):
    api.answers[("POST", "/contents/search")] = _refusal(401, "AUTHENTICATION", "UNAUTHORIZED", "Authorization failed.")
    a = _adapter()
    outcome, _, _ = _run(a, "oriane.contents", {"query": "cold brew"})
    assert outcome.kind == "provider_error" and "oriane.account" in outcome.detail and KEY not in outcome.detail
    assert a.context["resources"].get(OR.KIND, "main")["meta"]["status"] == "REVOKED"


def test_the_adapter_only_reads_and_never_acquires(api):
    a = _adapter()
    row = a.context["resources"].get(OR.KIND, "main")
    a._active({"account_id": "kc_1", "_name": "main"})
    for method, path in (("POST", "/contents/acquire"), ("POST", "/profiles/acquire/task"), ("POST", "/assets"),
                         ("GET", "/wallet"), ("GET", "/contents/search"), ("POST", "/contents/search/../acquire")):
        with pytest.raises(Err):
            a.call(row, method, path)
    assert not api.seen


def test_wired_by_name_and_unlisted():
    assert PROVIDERS["oriane"]["account"] == "active" and provider_status("oriane") in ("live", "ready")
    assert set(PROVIDERS["oriane"]["capabilities"]) == set(OR.ENDPOINTS) == set(OR.PRICING)
    for cap in OR.ENDPOINTS:
        assert not is_listed(cap) and OR.PRICING[cap] == {"base": 0, "per_result": 0}
    assert OR.VERIFIED == set()
    assert "oriane.account" in importlib.import_module("app.loops").REFUSED
    credentialed = importlib.import_module("app.adapters").LIVE_ADAPTERS["oriane"][2]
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
    oriane = importlib.import_module("app.adapters.oriane")
    seen = []

    def fake(method, url, **kw):
        req = httpx.Request(method, url)
        next(kw["auth"].auth_flow(req))
        seen.append((method, url.rsplit("/", 1)[1], req.headers.get("Authorization")))
        return _R(200, WORKSPACE)
    monkeypatch.setattr(oriane.keyed, "send", fake)
    db = m["db"].SessionLocal()
    try:
        org = db.query(m["models"].Organization).filter(m["models"].Organization.name.like("Acme%")).one().id
        a = oriane.OrianeAdapter(0)
        a.context = {"organization_id": org, "resources": m["executor"].ResourceStore(db, org, "oriane")}
        out = a.normalize("oriane.account", a.execute("oriane.account", a.validate_input("oriane.account", {"name": "main"}), None))
        path = out["connect_url"].replace("http://testserver", "")
    finally:
        db.close()
    r = client.get(path)
    assert r.status_code == 200 and "search social posts and creators with your Oriane account" in r.text and "Acme GTM" in r.text
    r = client.post(path, data={"api_key": KEY})
    assert r.status_code == 200 and "Oriane is connected" in r.text
    assert KEY not in r.text and seen == [("GET", "workspace", f"Bearer {KEY}")]
    db = m["db"].SessionLocal()
    try:
        row = db.query(m["models"].OrganizationResource).filter_by(organization_id=org, provider="oriane", name="main").one()
        keys = db.query(m["models"].ProviderKey).filter_by(organization_id=org).all()
        assert row.meta["status"] == "OK" and row.meta["team"] == "Acme Studio" and row.meta["key_hint"] == "WXYZ"
        assert len(keys) == 1 and KEY not in keys[0].sealed
    finally:
        db.close()
        importlib.import_module("app.config").get_settings.cache_clear()
