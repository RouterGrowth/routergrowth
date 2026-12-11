
from app.adapters import get_adapter
from app.adapters.apify import ACTORS, PRICING, VERIFIED, ApifyAdapter, _postprocess, actor_id
from app.adapters.base import RawProviderResponse
from app.adapters.mock import MockAdapter
from app.config import get_settings

SAMPLE_PAYLOADS = {
    "social.posts": {"platform": None, "handle": "someone", "limit": 3},
    "social.profile": {"platform": None, "handle": "someone", "limit": 3},
    "ads.search": {"query": "crm software", "limit": 3},
    "seo.serp": {"keyword": "best crm", "language": "en"},
    "web.search": {"query": "agent web search", "limit": 5},
    "web.scrape": {"url": "https://example.com/pricing"},
    "social.search": {"platform": None, "query": "openrouter", "limit": 3},
    "social.comments": {"platform": None, "url": "https://www.youtube.com/watch?v=abc", "limit": 3},
    "reviews.search": {"place": "ChIJN1t_tDeuEmsRUsoyG83frY4", "limit": 3},
    "local.places": {"query": "dentist", "location": "Lyon, France", "limit": 3},
    "person.enrich": {"profile_url": "https://www.linkedin.com/in/someone"},
    "company.enrich": {"domain": "example.com"},
    "company.search": {"query": "marketing agency", "location": "Lyon", "limit": 3},
    "people.search": {"titles": ["Head of Sales"], "limit": 5},
    "company.jobs": {"company": "openrouter", "limit": 3},
    "social.post": {"platform": None, "url": "https://x.com/someone/status/1728108619189874825"},
    "social.profile_search": {"platform": None, "query": "coffee roaster", "limit": 3},
    "social.followers": {"platform": None, "handle": "someone", "limit": 3},
    "social.transcript": {"platform": None, "url": "https://www.youtube.com/watch?v=abc"},
    "social.contact": {"platform": None, "handle": "someone"},
    "local.place": {"place": "ChIJN1t_tDeuEmsRUsoyG83frY4"},
}

PENDING_SMOKE = {("social.comments", "x"), ("social.comments", "twitter")} | {
    (cap, p) for cap in ("social.post", "social.profile_search", "social.followers", "social.transcript",
                         "social.contact", "local.place") for p in ACTORS[cap]}


def _resp(status, payload):
    return RawProviderResponse(status_code=status, payload=payload, duration_ms=10)


def test_registry_defaults_to_mock():
    get_settings.cache_clear()
    a = get_adapter("apify", "social.posts")
    assert isinstance(a, MockAdapter)


def test_registry_serves_live_apify_when_enabled(monkeypatch):
    monkeypatch.setenv("ENABLE_LIVE_PROVIDERS", "true")
    monkeypatch.setenv("APIFY_API_TOKEN", "apify_test_token")
    get_settings.cache_clear()
    try:
        for cap in ACTORS:
            assert type(get_adapter("apify", cap)).__name__ == "ApifyAdapter", cap
        assert type(get_adapter("leadmagic", "contact.find")).__name__ == "MockAdapter"
    finally:
        get_settings.cache_clear()


def test_validate_rejects_unwired_platform():
    a = ApifyAdapter(11_000)
    try:
        a.validate_input("social.posts", {"platform": "pinterest", "handle": "x"})
        assert False, "should have raised"
    except Exception as e:
        assert "not wired" in str(getattr(e, "message", e))


def test_validate_rejects_unknown_ads_platform():
    a = ApifyAdapter(11_000)
    try:
        a.validate_input("ads.search", {"query": "crm", "platform": "tiktok"})
        assert False, "should have raised"
    except Exception as e:
        assert "not wired" in str(getattr(e, "message", e))
    a.validate_input("ads.search", {"query": "crm"})
    try:
        a.validate_input("ads.search", {"query": "crm software", "platform": "google"})
        assert False, "should have raised"
    except Exception as e:
        assert "advertiser domain" in str(getattr(e, "message", e))
    a.validate_input("ads.search", {"query": "hubspot.com", "platform": "google"})


def test_classify_rules():
    a = ApifyAdapter(11_000)
    ok = a.classify("social.posts", _resp(201, {"items": [{"text": "hi"}]}))
    assert ok.kind == "succeeded" and ok.billable
    empty = a.classify("social.posts", _resp(201, {"items": []}))
    assert empty.kind == "no_match" and not empty.billable
    to = a.classify("social.posts", _resp(408, {"error": "t"}))
    assert to.kind == "provider_timeout" and not to.billable
    err_ = a.classify("social.posts", _resp(400, {"error": "bad actor input"}))
    assert err_.kind == "provider_error" and not err_.billable


def test_classify_serp_empty_organic_is_no_match():
    a = ApifyAdapter(11_000)
    page_no_organic = {"items": [{"searchQuery": {"term": "q"}, "organicResults": []}]}
    for cap in ("seo.serp", "web.search"):
        out = a.classify(cap, _resp(200, page_no_organic))
        assert out.kind == "no_match" and not out.billable, cap
    good = {"items": [{"organicResults": [{"title": "t", "url": "https://a", "description": "d"}]}]}
    assert a.classify("seo.serp", _resp(200, good)).kind == "succeeded"


def test_classify_scrape_empty_content_is_no_match():
    a = ApifyAdapter(11_000)
    empty = a.classify("web.scrape", _resp(200, {"items": [{"url": "https://a", "text": ""}]}))
    blocked = a.classify("web.scrape", _resp(200, {"items": [{"url": "https://www.reddit.com/r/x/about/rules/", "markdown": "Reddit"}]}))
    assert blocked.kind == "no_match" and not blocked.billable and "6 characters" in blocked.detail
    assert empty.kind == "no_match"
    ok = a.classify("web.scrape", _resp(200, {"items": [{"url": "https://a", "text": "Pricing starts at $49 a month for the starter plan, billed yearly."}]}))
    assert ok.kind == "succeeded"


def test_normalize_x_posts():
    a = ApifyAdapter(11_000)
    items = [{"id": "1", "url": "https://x.com/a/status/1", "text": "hello",
              "createdAt": "2026-09-01", "likeCount": 5, "replyCount": 2,
              "retweetCount": 1, "viewCount": 100,
              "author": {"name": "A", "userName": "a", "followers": 10}}]
    out = a.normalize("social.posts", _resp(200, {"items": items}))
    p = out["posts"][0]
    assert p["text"] == "hello" and p["engagement"]["likes"] == 5
    prof = a.normalize("social.profile", _resp(200, {"items": items}))
    assert prof["profile"]["handle"] == "a" and prof["profile"]["followers"] == 10


def test_normalize_x_profile_lifts_website_bio_links_and_expands_tco():
    a = ApifyAdapter(11_000)
    author = {"name": "Mira Cold", "userName": "miracold", "url": "https://x.com/miracold",
              "twitterUrl": "https://twitter.com/miracold", "followers": 13114, "isVerified": False,
              "isBlueVerified": True, "location": "Barcelona, Spain",
              "description": "CEO at https://t.co/aaa ($7M ARR). Connect:\nhttps://t.co/bbb\nhttps://t.co/ccc",
              "entities": {"description": {"urls": [
                               {"display_url": "FrostIQ.com", "expanded_url": "http://FrostIQ.com", "url": "https://t.co/aaa"},
                               {"display_url": "linkedin.com/in/mira", "expanded_url": "http://linkedin.com/in/mira-cold", "url": "https://t.co/bbb"},
                               {"display_url": "youtube.com/@miracold", "expanded_url": "http://youtube.com/@miracold", "url": "https://t.co/ccc"}]},
                           "url": {"urls": [{"display_url": "frostiq.com", "expanded_url": "https://frostiq.com", "url": "https://t.co/ddd"}]}},
              "professional": {"category": [{"id": 1, "name": "Entrepreneur"}], "professional_type": "Business"}}
    items = [{"id": "1", "url": "https://x.com/miracold/status/1", "text": "hi", "author": author}]
    prof = a.normalize("social.profile", _resp(200, {"items": items}))["profile"]
    assert prof["handle"] == "miracold" and prof["followers"] == 13114
    assert prof["verified"] is True
    assert prof["bio"] == "CEO at http://FrostIQ.com ($7M ARR). Connect:\nhttp://linkedin.com/in/mira-cold\nhttp://youtube.com/@miracold"
    assert prof["website"] == "https://frostiq.com" and prof["domain"] == "frostiq.com"
    assert prof["links"] == ["https://frostiq.com", "http://FrostIQ.com", "http://linkedin.com/in/mira-cold", "http://youtube.com/@miracold"]
    assert prof["is_business"] is True and prof["category"] == "Entrepreneur"
    assert prof["location"] == "Barcelona, Spain" and prof["profile_url"] == "https://twitter.com/miracold"
    assert "email" not in prof

    author["entities"] = {"description": {"urls": [{"expanded_url": "http://Enteroverdrive.com", "url": "https://t.co/e"},
                                                    {"expanded_url": "http://Appsaavy.com", "url": "https://t.co/f"}]},
                          "url": {"urls": [{"expanded_url": "https://appsaavy.com/?utm_source=x", "url": "https://t.co/g"}]}}
    author["name"], author["userName"] = "Ivan Escobar | GTM Engineer", "agtmengineer"
    prof = a.normalize("social.profile", _resp(200, {"items": items}))["profile"]
    assert prof["domain"] == "appsaavy.com" and prof["website"] == "https://appsaavy.com/?utm_source=x"

    bare = [{"id": "2", "text": "x", "author": {"name": "G", "userName": "g", "followers": 1, "description": "Head of GTM @ Growth Ignition"}}]
    prof = a.normalize("social.profile", _resp(200, {"items": bare}))["profile"]
    assert prof["bio"] == "Head of GTM @ Growth Ignition" and "website" not in prof and "domain" not in prof


def test_empty_profile_is_a_free_no_match_on_every_platform():
    a = ApifyAdapter(11_000)
    x_miss = [{"id": "", "url": "", "text": "", "createdAt": "", "author": {}}]
    misses = {
        "x": x_miss,
        "x, no author key": [{"type": "tweet", "noResults": True}],
        "instagram": [{"inputUrl": "https://www.instagram.com/nobody/", "error": "not_found",
                       "errorDescription": "Page not found"}],
        "facebook": [{"url": "https://www.facebook.com/nobody/", "error": "Page not available"}],
        "tiktok": [{"authorMeta": {}}],
        "youtube": [{"channelName": "", "numberOfSubscribers": None}],
    }
    for platform, items in misses.items():
        out = a.classify("social.profile", _resp(200, {"items": items}))
        assert out.kind == "no_match" and out.billable is False, platform
        assert "empty profile" in out.detail, platform

    assert a.classify("social.posts", _resp(200, {"items": x_miss})).kind == "no_match"
    assert a.normalize("social.posts", _resp(200, {"items": x_miss}))["provider_items"] == 0

    for items in ([{"id": "1", "url": "https://x.com/TaylorAHaren/status/1", "text": "hi",
                    "author": {"name": "Taylor Haren", "userName": "TaylorAHaren", "followers": 5400}}],
                  [{"username": "brand", "fullName": "Brand Co", "followersCount": 12000}],
                  [{"authorMeta": {"name": "u", "nickName": "U", "fans": 5000}}],
                  [{"channelName": "Growth Channel", "numberOfSubscribers": 88000}],
                  [{"title": "CERN", "pageName": "cern", "followers": 1_000_000}]):
        out = a.classify("social.profile", _resp(200, {"items": items}))
        assert out.kind == "succeeded" and out.billable, items
    new = [{"id": "2", "url": "https://x.com/fresh/status/2", "text": "first", "author": {"userName": "fresh", "followers": 0}}]
    assert a.classify("social.profile", _resp(200, {"items": new})).kind == "succeeded"


def test_normalize_instagram_posts_and_profile():
    a = ApifyAdapter(11_000)
    items = [{"shortCode": "Cx1", "url": "https://www.instagram.com/p/Cx1/",
              "caption": "new drop", "timestamp": "2026-08-30T10:00:00Z",
              "likesCount": 42, "commentsCount": 7, "videoViewCount": 900}]
    p = a.normalize("social.posts", _resp(200, {"items": items}))["posts"][0]
    assert p["id"] == "Cx1" and p["text"] == "new drop"
    assert p["engagement"]["likes"] == 42 and p["engagement"]["replies"] == 7
    assert p["engagement"]["views"] == 900 and p["created_at"] == "2026-08-30T10:00:00Z"

    profile_items = [{"username": "brand", "fullName": "Brand Co",
                      "followersCount": 12000, "biography": "we ship", "verified": True}]
    prof = a.normalize("social.profile", _resp(200, {"items": profile_items}))["profile"]
    assert prof["handle"] == "brand" and prof["followers"] == 12000
    assert prof["bio"] == "we ship" and prof["verified"] is True
    assert "website" not in prof and "email" not in prof and "domain" not in prof


def test_normalize_instagram_profile_lifts_bio_link_email_and_business_fields():
    a = ApifyAdapter(11_000)
    studio = [{"username": "atelier.nord", "fullName": "Atelier Nord", "url": "https://www.instagram.com/atelier.nord/",
               "followersCount": 8100, "biography": "Interior architecture studio, Lyon. hello@atelier-nord.fr",
               "externalUrl": "https://linktr.ee/ateliernord",
               "externalUrls": [{"title": "site", "url": "https://www.atelier-nord.fr/projects"},
                                {"title": "linktree", "lynx_url": "https://linktr.ee/ateliernord"}],
               "isBusinessAccount": True, "businessCategoryName": "Interior Design Studio", "verified": False}]
    prof = a.normalize("social.profile", _resp(200, {"items": studio}))["profile"]
    assert prof["name"] == "Atelier Nord" and prof["profile_url"] == "https://www.instagram.com/atelier.nord/"
    assert prof["website"] == "https://www.atelier-nord.fr/projects" and prof["domain"] == "atelier-nord.fr"
    assert prof["links"] == ["https://linktr.ee/ateliernord", "https://www.atelier-nord.fr/projects"]
    assert prof["email"] == "hello@atelier-nord.fr"
    assert prof["is_business"] is True and prof["category"] == "Interior Design Studio"

    kelly = [{"username": "kellywearstler", "fullName": "Kelly Wearstler", "biography": "DESIGN ARCHITECTURE", "verified": True,
              "externalUrls": [{"url": "https://wearstlerworld.substack.com/"}, {"url": "https://www.kellywearstler.com/home"},
                               {"url": "https://nymag.com/article/2026/09/kelly-wearstler-portugal.html"},
                               {"url": "https://shopmy.us/kellywearstler/design"}, {"url": "http://www.sidehustlegallery.com"}]}]
    prof = a.normalize("social.profile", _resp(200, {"items": kelly}))["profile"]
    assert prof["website"] == "https://www.kellywearstler.com/home" and prof["domain"] == "kellywearstler.com"
    assert len(prof["links"]) == 5
    unsure = [{"username": "curator.x", "fullName": "Curator", "biography": "",
               "externalUrls": [{"url": "https://wearstlerworld.substack.com/"}, {"url": "https://nymag.com/a"}, {"url": "https://sidehustlegallery.com"}]}]
    prof = a.normalize("social.profile", _resp(200, {"items": unsure}))["profile"]
    assert prof["website"] == "https://wearstlerworld.substack.com/" and "domain" not in prof
    single = [{"username": "curator.x", "fullName": "Curator", "biography": "", "externalUrl": "https://sidehustlegallery.com"}]
    assert a.normalize("social.profile", _resp(200, {"items": single}))["profile"]["domain"] == "sidehustlegallery.com"

    explicit = [{"username": "b", "fullName": "B", "biography": "x", "businessEmail": "Team@B.co ",
                 "externalUrl": "https://linktr.ee/b"}]
    prof = a.normalize("social.profile", _resp(200, {"items": explicit}))["profile"]
    assert prof["email"] == "team@b.co" and prof["website"] == "https://linktr.ee/b"
    assert "domain" not in prof


def test_normalize_tiktok_posts_and_profile():
    a = ApifyAdapter(11_000)
    items = [{"id": "7301", "text": "pov: growth", "webVideoUrl": "https://www.tiktok.com/@u/video/7301",
              "createTimeISO": "2026-08-29T12:00:00Z", "diggCount": 300,
              "commentCount": 12, "shareCount": 40, "playCount": 9000,
              "authorMeta": {"name": "u", "nickName": "U", "fans": 5000,
                             "signature": "daily growth", "verified": False}}]
    p = a.normalize("social.posts", _resp(200, {"items": items}))["posts"][0]
    assert p["url"].endswith("/7301") and p["engagement"]["likes"] == 300
    assert p["engagement"]["views"] == 9000
    prof = a.normalize("social.profile", _resp(200, {"items": items}))["profile"]
    assert prof["handle"] == "u" and prof["followers"] == 5000
    assert prof["bio"] == "daily growth" and "website" not in prof

    items[0]["authorMeta"].update({"bioLink": "https://www.uhomes.build", "profileUrl": "https://www.tiktok.com/@u",
                                   "commerceUserInfo": {"commerceUser": True}})
    prof = a.normalize("social.profile", _resp(200, {"items": items}))["profile"]
    assert prof["website"] == "https://www.uhomes.build" and prof["domain"] == "uhomes.build"
    assert prof["profile_url"] == "https://www.tiktok.com/@u" and prof["is_business"] is True


def test_normalize_youtube_posts():
    a = ApifyAdapter(11_000)
    items = [{"id": "vid1", "title": "How we grew", "url": "https://www.youtube.com/watch?v=vid1",
              "date": "2026-08-20", "likes": 150, "viewCount": 4000,
              "channelName": "Growth Channel", "numberOfSubscribers": 88000}]
    p = a.normalize("social.posts", _resp(200, {"items": items}))["posts"][0]
    assert p["text"] == "How we grew" and p["engagement"]["views"] == 4000
    assert p["author"] == "Growth Channel" and "author_url" not in p
    prof = a.normalize("social.profile", _resp(200, {"items": items}))["profile"]
    assert prof["name"] == "Growth Channel" and prof["followers"] == 88000
    assert "profile_url" not in prof

    items[0].update({"channelUrl": "https://www.youtube.com/@growthchannel", "channelLocation": "Austin, TX",
                     "channelDescriptionLinks": [{"text": "Instagram", "url": "https://www.instagram.com/growth"},
                                                 {"text": "Site", "url": "https://growth.agency"}]})
    prof = a.normalize("social.profile", _resp(200, {"items": items}))["profile"]
    assert prof["profile_url"] == "https://www.youtube.com/@growthchannel" and prof["location"] == "Austin, TX"
    assert prof["website"] == "https://growth.agency" and prof["domain"] == "growth.agency"
    assert prof["links"] == ["https://www.instagram.com/growth", "https://growth.agency"]
    items[0]["channelUsername"] = "@growthchannel"
    p = a.normalize("social.search", _resp(200, {"items": items}))["posts"][0]
    assert p["author"] == "@growthchannel" and p["author_url"] == "https://www.youtube.com/@growthchannel"


def test_search_and_comment_rows_carry_author_url_for_the_profile_step():
    a = ApifyAdapter(11_000)
    tiktok = [{"id": "1", "text": "kitchen reveal", "webVideoUrl": "https://www.tiktok.com/@maison/video/1",
               "authorMeta": {"name": "maison", "nickName": "Maison", "profileUrl": "https://www.tiktok.com/@maison"}}]
    p = a.normalize("social.search", _resp(200, {"items": tiktok}))["posts"][0]
    assert p["author"] == "maison" and p["author_url"] == "https://www.tiktok.com/@maison"
    ig = [{"shortCode": "C1", "url": "https://www.instagram.com/p/C1/", "caption": "#interiordesign", "ownerUsername": "studio.b"}]
    p = a.normalize("social.search", _resp(200, {"items": ig}))["posts"][0]
    assert p["author"] == "studio.b" and "author_url" not in p
    comments = [{"cid": "9", "text": "do you ship to Lyon?", "uniqueId": "buyer1",
                 "user": {"username": "buyer1", "profileUrl": "https://www.tiktok.com/@buyer1"}}]
    c = a.normalize("social.comments", _resp(200, {"items": comments}))["comments"][0]
    assert c["author"] == "buyer1" and c["author_url"] == "https://www.tiktok.com/@buyer1"


def test_linkedin_search_rows_keep_zero_counts_and_the_author():
    a = ApifyAdapter(11_000)
    post = {"id": "75", "linkedinUrl": "https://www.linkedin.com/posts/x-75", "content": "on recrute",
            "author": {"name": "Dana K.", "publicIdentifier": "danak", "linkedinUrl": "https://www.linkedin.com/in/danak"},
            "engagement": {"likes": 0, "comments": 0, "shares": 0}, "comments": []}
    p = a.normalize("social.search", _resp(200, {"items": [post]}))["posts"][0]
    assert p["engagement"] == {"likes": 0, "replies": 0, "reposts": 0, "views": None}
    assert p["author_handle"] == "danak" and p["author_url"] == "https://www.linkedin.com/in/danak"
    post["engagement"] = {"likes": 7, "comments": 3, "shares": 1}
    assert a.normalize("social.search", _resp(200, {"items": [post]}))["posts"][0]["engagement"]["replies"] == 3


def test_normalize_ads():
    a = ApifyAdapter(11_000)
    items = [{"pageName": "Acme", "url": "https://www.facebook.com/ads/library/?id=1",
              "startDate": "2026-08-01",
              "snapshot": {"title": "Try Acme", "body": {"text": "The best CRM."}}}]
    out = a.normalize("ads.search", _resp(200, {"items": items}))
    ad = out["ads"][0]
    assert ad["advertiser"] == "Acme" and ad["headline"] == "Try Acme"
    assert ad["text"] == "The best CRM." and ad["started_at"] == "2026-08-01"


def test_meta_ads_keep_the_advertiser_named_in_the_query():
    hitachi = {"pageName": "Hitachi High-Tech Corporation", "snapshot": {"body": {"text": "seeing the invisible"}}}
    own = {"pageName": "Invisible Technologies", "snapshot": {"body": {"text": "Train your AI"}}}
    kept = _postprocess("ads.search", {"query": "Invisible Technologies", "platform": "meta"}, [hitachi, own])
    assert [k["pageName"] for k in kept] == ["Invisible Technologies"] and kept[0]["_match"] == "advertiser"
    by_domain = _postprocess("ads.search", {"query": "invisibletech.ai"}, [hitachi, own])
    assert [k["pageName"] for k in by_domain] == ["Invisible Technologies"]
    keyword = _postprocess("ads.search", {"query": "crm software"}, [hitachi])
    assert keyword[0]["_match"] == "keyword"
    out = ApifyAdapter(0).normalize("ads.search", _resp(200, {"items": kept}))
    assert out["match"] == "advertiser" and out["ads"][0]["text"] == "Train your AI"
    assert _postprocess("ads.search", {"query": "hubspot.com", "platform": "google"}, [hitachi]) == [hitachi]


def test_meta_ads_input_takes_a_page_url_or_a_phrase():
    build = ACTORS["ads.search"]["meta"][1]
    page = "https://www.facebook.com/SHEINOFFICIAL"
    assert build({"query": page, "limit": 5})["startUrls"] == [{"url": page}]
    assert _postprocess("ads.search", {"query": page}, [{"pageName": "SHEIN"}])[0]["_match"] == "advertiser"
    assert "search_type=keyword_exact_phrase" in build({"query": "Invisible Technologies"})["startUrls"][0]["url"]
    assert "search_type=keyword_unordered" in build({"query": "crm"})["startUrls"][0]["url"]


def test_normalize_meta_ad_shape():
    item = {"pageName": "Sephora", "adArchiveID": "1229350099285014", "startDate": 1773644400,
            "startDateFormatted": "2026-03-16T07:00:00.000Z",
            "snapshot": {"displayFormat": "DCO", "title": "{{product.name}}", "body": {"text": "{{product.brand}}"},
                         "cards": [{"title": "Our App = Your Beauty BFF", "body": "Major beauty benefits",
                                    "videoPreviewImageUrl": "https://scontent/preview.jpg"}],
                         "images": [], "videos": []}}
    ad = ApifyAdapter(0).normalize("ads.search", _resp(200, {"items": [item]}))["ads"][0]
    assert ad == {"advertiser": "Sephora", "headline": "Our App = Your Beauty BFF", "text": "Major beauty benefits",
                  "url": "https://www.facebook.com/ads/library/?id=1229350099285014",
                  "started_at": "2026-03-16T07:00:00.000Z", "format": "DCO",
                  "preview_url": "https://scontent/preview.jpg"}
    bare = ApifyAdapter(0).normalize("ads.search", _resp(200, {"items": [{"pageName": "X", "startDate": 1790319600}]}))
    assert bare["ads"][0]["started_at"] == "2026-09-25T07:00:00Z"


def test_normalize_google_ocr_ads():
    ocr = {"advertiserName": "Christopher Charles Chavez", "format": "TEXT", "firstShown": "2025-09-24T03:37:27.457Z",
           "adLibraryUrl": "https://adstransparency.google.com/advertiser/AR1/creative/CR1",
           "variations": [{"imageUrl": "https://tpc/simgad/1", "clickUrl": "https://invisibletech.ai",
                           "headline": "Invisible: Make Al Work",
                           "description": "w www.invisibletech.ai/ We've Trained >80% of the World's Top Al Models"}]}
    typed = {"advertiserName": "C", "format": "TEXT",
             "variations": [{"body": "We&#39;ve Trained 80% of the World&#39;s Top AI Models", "headline": "Compare Scale"}]}
    video = {"advertiserName": "C", "format": "VIDEO",
             "variations": [{"videoUrl": "https://googlevideo/1"},
                            {"headline": "Invisible raises $100M", "description": "If AI is a magic wand"}]}
    ads = ApifyAdapter(0).normalize("ads.search", _resp(200, {"items": [ocr, typed, video]}))["ads"]
    assert ads[0]["headline"] == "Invisible: Make Al Work"
    assert ads[0]["text"] == "We've Trained >80% of the World's Top Al Models"
    assert ads[0]["preview_url"] == "https://tpc/simgad/1"
    assert ads[1]["text"] == "We've Trained 80% of the World's Top AI Models"
    assert (ads[2]["headline"], ads[2]["text"]) == ("Invisible raises $100M", "If AI is a magic wand")


def test_normalize_serp_and_web_search():
    a = ApifyAdapter(11_000)
    items = [{"searchQuery": {"term": "best crm"},
              "organicResults": [
                  {"position": 1, "title": "Top CRMs", "url": "https://a.com", "description": "list"},
                  {"position": 2, "title": "CRM guide", "url": "https://b.com", "description": "guide"},
              ]}]
    for cap in ("seo.serp", "web.search"):
        out = a.normalize(cap, _resp(200, {"items": items}))
        assert len(out["results"]) == 2, cap
        assert out["results"][0] == {"position": 1, "title": "Top CRMs",
                                     "url": "https://a.com", "domain": "a.com", "snippet": "list"}


def test_normalize_web_scrape():
    a = ApifyAdapter(11_000)
    items = [{"url": "https://example.com/pricing", "text": "Pricing body",
              "markdown": "# Pricing\n\nPlans.", "metadata": {"title": "Pricing – Example"}}]
    out = a.normalize("web.scrape", _resp(200, {"items": items}))
    assert out == {"url": "https://example.com/pricing", "title": "Pricing – Example",
                   "markdown": "# Pricing\n\nPlans."}
    out = a.normalize("web.scrape", _resp(200, {"items": [{"url": "https://a", "text": "body"}]}))
    assert out["markdown"] == "body"


def test_every_wired_platform_has_actor_builder_and_pricing():
    for cap, platforms in ACTORS.items():
        for platform, (actor, build) in platforms.items():
            payload = dict(SAMPLE_PAYLOADS[cap])
            if payload.get("platform", "absent") is None:
                payload["platform"] = platform if platform != "*" else ""
            assert "~" in actor_id(cap, platform, payload)
            out = build(payload)
            assert isinstance(out, dict) and out, (cap, platform)
            assert platform in PRICING[cap] or "*" in PRICING[cap], (cap, platform)






def test_people_search_maps_router_seniority_to_linkedin_ids():
    build = ACTORS["people.search"]["*"][1]
    out = build({"seniority": ["entry", "manager", "director", "vp", "cxo", "partner", "owner"]})
    assert out["seniorityLevelIds"] == ["110", "200", "210", "220", "300", "310", "320"]






def test_normalize_search_handles_linkedin_and_reddit_shapes():
    a = ApifyAdapter(0)
    items = [
        {"linkedinUrl": "https://www.linkedin.com/posts/x", "content": "AI agents are eating growth",
         "author": {"name": "Jane", "linkedinUrl": "https://www.linkedin.com/in/jane"},
         "postedAt": {"timestamp": 1756700000000, "date": "2026-09-01"},
         "engagement": {"likes": 40, "comments": 6, "shares": 2}},
        {"id": "t3_abc", "url": "https://www.reddit.com/r/startups/comments/abc/", "title": "Best CRM?",
         "body": "We are two people...", "communityName": "r/startups", "upVotes": 12,
         "numberOfComments": 30, "createdAt": "2026-09-01T00:00:00.000Z", "username": "founder"},
    ]
    out = a.normalize("social.search", _resp(200, {"items": items}))
    li, rd = out["posts"]
    assert li["url"].endswith("/posts/x") and li["author"] == "Jane"
    assert li["created_at"] == "2025-09-01T04:13:20Z"
    assert li["engagement"] == {"likes": 40, "replies": 6, "reposts": 2, "views": None}
    assert rd["text"] == "Best CRM?" and rd["body"].startswith("We are") and rd["community"] == "r/startups"
    assert rd["engagement"]["likes"] == 12 and rd["engagement"]["replies"] == 30 and rd["author"] == "founder"


def test_normalize_comments_filters_typed_post_rows():
    a = ApifyAdapter(0)
    reddit = [{"dataType": "post", "title": "Best CRM?", "body": "..."},
              {"dataType": "comment", "id": "c1", "body": "HubSpot free tier", "username": "u1",
               "upVotes": 5, "createdAt": "2026-09-01", "url": "https://www.reddit.com/r/x/c1"}]
    assert a.classify("social.comments", _resp(200, {"items": reddit})).kind == "succeeded"
    out = a.normalize("social.comments", _resp(200, {"items": reddit}))
    assert out["provider_items"] == 1 and out["comments"][0] == {
        "id": "c1", "text": "HubSpot free tier", "author": "u1", "likes": 5, "replies": None,
        "created_at": "2026-09-01", "url": "https://www.reddit.com/r/x/c1"}
    post_only = [{"dataType": "post", "title": "x"}]
    assert a.classify("social.comments", _resp(200, {"items": post_only})).kind == "no_match"
    yt = [{"cid": "y1", "comment": "great video", "author": "@viewer", "voteCount": 12, "replyCount": 1,
           "publishedTimeText": "2 days ago", "pageUrl": "https://www.youtube.com/watch?v=abc"}]
    c = a.normalize("social.comments", _resp(200, {"items": yt}))["comments"][0]
    assert c["text"] == "great video" and c["likes"] == 12 and c["author"] == "@viewer"
    tt = [{"cid": "t1", "text": "love it", "uniqueId": "user1", "diggCount": 3, "replyCommentTotal": 0,
           "createTimeISO": "2026-09-01T00:00:00Z", "videoWebUrl": "https://www.tiktok.com/@u/video/1"}]
    c = a.normalize("social.comments", _resp(200, {"items": tt}))["comments"][0]
    assert c["author"] == "user1" and c["likes"] == 3


def test_normalize_reviews():
    a = ApifyAdapter(0)
    items = [{"title": "Cafe Example", "placeId": "ChIJabc", "address": "1 Example St", "totalScore": 4.4,
              "reviewsCount": 120, "url": "https://maps.google.com/?cid=1",
              "name": "A. Reviewer", "text": "Great coffee", "stars": 5,
              "publishedAtDate": "2026-08-30T10:00:00.000Z", "reviewUrl": "https://maps.google.com/r/1",
              "responseFromOwnerText": "Thanks!"}]
    out = a.normalize("reviews.search", _resp(200, {"items": items}))
    assert out["place"] == {"name": "Cafe Example", "place_id": "ChIJabc", "address": "1 Example St",
                            "rating": 4.4, "reviews_count": 120, "url": "https://maps.google.com/?cid=1"}
    assert out["reviews"][0]["rating"] == 5 and out["reviews"][0]["owner_response"] == "Thanks!"





def test_linkedin_posts_leave_reposts_out_and_a_repost_names_who_shared_it():
    for cap in ("social.posts", "social.profile"):
        for handle in ("noap", "company/vinted"):
            inp = ACTORS[cap]["linkedin"][1]({"handle": handle, "limit": 3})
            if cap == "social.posts" or handle == "noap":
                assert inp["includeReposts"] is False and "includeQuotePosts" not in inp
    a = ApifyAdapter(0)
    repost = {"type": "post", "id": "75", "linkedinUrl": "https://www.linkedin.com/posts/ruim_x-75", "content": "Finland, you're up!",
              "author": {"name": "Rui M.", "publicIdentifier": "ruim", "linkedinUrl": "https://www.linkedin.com/in/ruim"},
              "repostedBy": {"name": "Noa P.", "publicIdentifier": "noap", "universalName": None,
                             "linkedinUrl": "https://www.linkedin.com/in/noap"},
              "header": {"text": "Noa P. reposted this"}}
    own = {k: v for k, v in repost.items() if k not in ("repostedBy", "header")}
    shared, written = a.normalize("social.posts", _resp(200, {"items": [repost, own]}))["posts"]
    assert shared["author"] == "Rui M." and shared["reposted_by"] == "Noa P." and shared["reposted_by_handle"] == "noap"
    assert "reposted_by" not in written
    prof = a.normalize("social.profile", _resp(200, {"items": [repost]}))["profile"]
    assert prof["name"] == "Noa P." and prof["handle"] == "noap"














def test_person_enrich_keeps_the_whole_profile():
    a = ApifyAdapter(0)
    item = {"firstName": "Bill", "lastName": "Gates", "headline": "Chair, Gates Foundation",
            "linkedinUrl": "https://www.linkedin.com/in/williamhgates", "websites": ["https://gatesnot.es/AI"],
            "openToWork": False, "hiring": False, "premium": True, "influencer": True, "verified": True,
            "followerCount": 40752083, "connectionsCount": 8, "photo": "https://media.licdn.com/p.jpg",
            "industry": {"id": 131, "name": "Philanthropic Fundraising Services"},
            "location": {"linkedinText": "Seattle, Washington, United States", "countryCode": "US"},
            "experience": [{"position": "Co-chair", "companyName": "Gates Foundation", "startDate": {"year": 2000}}],
            "education": [{"schoolName": "Harvard University", "schoolLinkedinUrl": "https://www.linkedin.com/company/1646/",
                           "degree": None, "startDate": {"year": 1973, "text": "1973"}, "endDate": {"year": 1975, "text": "1975"}},
                          "not a dict"],
            "skills": [{"name": "Philanthropy"}, "Software", {"name": ""}],
            "languages": [{"name": "English", "proficiency": "Native"}, "French"],
            "certifications": [{"title": "Pilot licence", "issuedBy": "FAA", "issuedAt": "Jan 2001"}, {"issuedBy": "no title"}],
            "honorsAndAwards": [{"title": "Presidential Medal of Freedom", "issuedBy": "White House"}],
            "projects": [], "publications": [], "volunteering": [{"role": "Trustee", "organizationName": "Lakeside"}],
            "receivedRecommendations": [{"description": "great"}]}
    out = a.normalize("person.enrich", _resp(200, {"items": [item]}))
    p = out["person"]
    assert p["followers"] == 40752083 and p["connections"] == 8 and p["photo_url"].endswith("p.jpg")
    assert p["industry"] == "Philanthropic Fundraising Services" and p["country_code"] == "US"
    assert p["premium"] and p["verified"] and p["influencer"] and not p["open_to_work"]
    assert p["websites"] == ["https://gatesnot.es/AI"] and p["location"] == "Seattle, Washington, United States"
    assert out["education"] == [{"school": "Harvard University", "school_linkedin_url": "https://www.linkedin.com/company/1646/",
                                 "degree": "", "field_of_study": "", "start": "1973", "end": "1975", "description": ""}]
    assert out["skills"] == ["Philanthropy", "Software"]
    assert out["languages"] == [{"name": "English", "proficiency": "Native"}, {"name": "French", "proficiency": ""}]
    assert out["certifications"] == [{"title": "Pilot licence", "issuer": "FAA", "date": "Jan 2001", "url": "", "description": ""}]
    assert out["honors"][0]["issuer"] == "White House" and out["projects"] == [] and out["publications"] == []
    assert out["volunteering"] == [{"title": "Trustee", "issuer": "Lakeside", "date": "", "description": ""}]
    assert out["recommendations_count"] == 1
    from app.catalog import CAPABILITIES
    assert set(CAPABILITIES["person.enrich"]["output_fields"]) <= set(out)






def test_unwired_comment_urls_are_refused_by_name():
    a = ApifyAdapter(0)
    try:
        a.validate_input("social.comments", {"url": "https://www.facebook.com/cern/posts/1", "limit": 5})
    except Exception as e:
        assert "platform 'facebook'" in str(e) and "None" not in str(e)
    else:
        raise AssertionError("facebook comments are not wired and must be refused")




def test_post_timestamps_become_iso_utc():
    a = ApifyAdapter(0)
    x = [{"id": "1", "url": "https://x.com/a/status/1", "text": "hi", "createdAt": "Sat Sep 12 21:02:15 +0000 2026",
          "author": {"name": "A", "userName": "a"}}]
    p = a.normalize("social.search", _resp(200, {"items": x}))["posts"][0]
    assert p["created_at"] == "2026-09-12T21:02:15Z" and p["author_handle"] == "a"
    li = [{"linkedinUrl": "https://www.linkedin.com/posts/x", "content": "c", "postedAt": {"timestamp": 1788961772805}}]
    assert a.normalize("social.search", _resp(200, {"items": li}))["posts"][0]["created_at"] == "2026-09-09T13:49:32Z"
    iso = [{"id": "2", "url": "https://x", "text": "t", "createdAt": "2026-09-01T00:00:00.000Z"}]
    assert a.normalize("social.search", _resp(200, {"items": iso}))["posts"][0]["created_at"] == "2026-09-01T00:00:00.000Z"




def test_serp_fallback_rows_carry_a_domain_and_company_urls_lose_the_slash():
    a = ApifyAdapter(0)
    page = [{"organicResults": [{"position": 1, "title": "t", "url": "https://www.reddit.com/r/a/comments/1/x", "description": "d"}]}]
    row = a.normalize("seo.serp", _resp(200, {"items": page}))["results"][0]
    assert row["domain"] == "reddit.com"
    co = [{"name": "Greptile", "linkedinUrl": "https://www.linkedin.com/company/greptile/", "website": "https://greptile.com"}]
    assert a.normalize("company.search", _resp(200, {"items": co}))["companies"][0]["linkedin_url"] == "https://www.linkedin.com/company/greptile"


def test_x_post_preserves_author_photo():
    from app.adapters.apify import _post_row
    row=_post_row({'id':'123','url':'https://x.com/person/status/123','text':'A public post',
                   'author':{'name':'Person','userName':'person','profilePicture':'https://pbs.twimg.com/profile_images/1/avatar_normal.jpg'}})
    assert row['author_avatar_url']=='https://pbs.twimg.com/profile_images/1/avatar_normal.jpg'
    assert row['author_handle']=='person'


def test_instagram_reel_reads_its_play_count():
    from app.adapters.apify import _post_row
    row=_post_row({'id':'3982620889635827324','url':'https://www.instagram.com/p/DdFHJkpyy58/','likesCount':1141663,
                   'commentsCount':13689,'videoViewCount':None,'videoPlayCount':31192526})
    assert row['engagement']['views']==31192526


def test_facebook_post_preserves_profile_picture_url():
    from app.adapters.apify import _post_row
    photo='https://scontent.example.fbcdn.net/profile.jpg'
    row=_post_row({'url':'https://www.facebook.com/groups/example/posts/123/',
                   'message':'Looking for a CRM',
                   'author':{'name':'Public Author','profile_picture_url':photo}})
    assert row['author_avatar_url']==photo




def test_reddit_search_optional_freshness_preserves_default():
    import pytest
    from app.adapters.apify import _reddit_search_input
    payload={"platform":"reddit","query":"crm","limit":10}
    assert _reddit_search_input(payload)["timeframe"]=="all"
    assert _reddit_search_input({**payload,"timeframe":"month"})["timeframe"]=="month"
    with pytest.raises(Exception) as caught:
        ApifyAdapter(0).validate_input("social.search",{**payload,"timeframe":"invalid"})
    assert "timeframe" in str(caught.value)



def _through(cap, payload, raw_items, adapter=None):
    from app.adapters.apify import _postprocess
    a = adapter or ApifyAdapter(0)
    p = a.validate_input(cap, payload)
    return a, p, _resp(200, {"items": _postprocess(cap, p, raw_items), "run": {"id": "r1"}})


def _refused(cap, payload, needle):
    try:
        ApifyAdapter(0).validate_input(cap, payload)
    except Exception as e:
        assert needle in str(getattr(e, "message", e)), str(e)
    else:
        raise AssertionError(f"{cap} {payload} should be refused")




def test_social_post_normalizes_reddit_linkedin_and_x():
    reddit_rows = [{"_type": "post", "_post_id": "t3_1k2vnz0", "_status": "found", "id": "1k2vnz0",
                    "title": "Mark and Helly's relationship is kinda strange", "subreddit": "SeveranceAppleTVPlus",
                    "author": "leninzen", "score": 1840, "num_comments": 227, "created_utc": 1745062800,
                    "permalink": "/r/SeveranceAppleTVPlus/comments/1k2vnz0/mark_and_hellys/",
                    "url": "https://i.redd.it/image.jpg", "selftext": "Watching their dynamic again and..."},
                   {"_type": "comment", "_post_id": "t3_1k2vnz0", "_status": "found", "id": "t1_mnx5qs6",
                    "author": "leninzen", "score": 1202, "body": "You do see it slowly build tbh."}]
    a, _, resp = _through("social.post", {"url": "https://www.reddit.com/r/SeveranceAppleTVPlus/comments/1k2vnz0/"}, reddit_rows)
    assert a.classify("social.post", resp).kind == "succeeded"
    out = a.normalize("social.post", resp)
    assert out["platform"] == "reddit"
    post = out["post"]
    assert post["url"] == "https://www.reddit.com/r/SeveranceAppleTVPlus/comments/1k2vnz0/mark_and_hellys/"
    assert post["text"].startswith("Mark and Helly") and post["body"].startswith("Watching")
    assert post["community"] == "SeveranceAppleTVPlus" and post["author"] == "leninzen"
    assert post["engagement"]["likes"] == 1840 and post["engagement"]["replies"] == 227
    assert post["created_at"] == "2025-04-19T11:40:00Z"

    linkedin_rows = [{"post": {"id": "7302346926123798528", "url": "https://www.linkedin.com/feed/update/urn:li:activity:7302346926123798528",
                               "created_at": {"timestamp": 1733574820000, "date": "2024-12-07 12:33:40"},
                               "text": "Post content text goes here...", "type": "video"},
                      "author": {"name": "Author Name", "headline": "CEO", "profile_url": "https://www.linkedin.com/in/author-profile",
                                 "profile_picture": "https://media.licdn.com/profile.jpg"},
                      "stats": {"total_reactions": 250, "comments": 45, "shares": 12}}]
    a, _, resp = _through("social.post", {"url": "https://www.linkedin.com/posts/satyanadella_x-activity-7302346926123798528-jitu"}, linkedin_rows)
    post = a.normalize("social.post", resp)["post"]
    assert post["id"] == "7302346926123798528" and post["text"] == "Post content text goes here..."
    assert post["author"] == "Author Name" and post["author_url"] == "https://www.linkedin.com/in/author-profile"
    assert post["author_avatar_url"] == "https://media.licdn.com/profile.jpg" and post["is_video"] is True
    assert post["engagement"] == {"likes": 250, "replies": 45, "reposts": 12, "views": None}
    assert post["created_at"] == "2024-12-07T12:33:40Z"

    x_rows = [{"type": "tweet", "id": "1728107610631729415", "url": "https://x.com/other/status/1728107610631729415", "text": "quoted"},
              {"type": "tweet", "id": "1728108619189874825", "url": "https://x.com/elonmusk/status/1728108619189874825",
               "text": "More than 10 per human on average", "likeCount": 104121, "replyCount": 6526, "retweetCount": 11311,
               "createdAt": "Fri Nov 24 17:49:36 +0000 2023", "author": {"userName": "elonmusk", "name": "Elon Musk"}}]
    a, _, resp = _through("social.post", {"url": "https://x.com/elonmusk/status/1728108619189874825"}, x_rows)
    post = a.normalize("social.post", resp)["post"]
    assert post["id"] == "1728108619189874825" and post["author_handle"] == "elonmusk"
    assert post["created_at"] == "2023-11-24T17:49:36Z" and post["engagement"]["reposts"] == 11311

    a, _, resp = _through("social.post", {"url": "https://www.reddit.com/r/x/comments/gone/"},
                          [{"_type": "post", "_status": "not_found", "id": "gone"}])
    outcome = a.classify("social.post", resp)
    assert outcome.kind == "no_match" and outcome.billable is False


def test_instagram_post_needs_the_real_post_not_any_row_with_a_url():
    url = "https://www.instagram.com/p/CxHCzO2MjP-/"
    for rows in ([{"url": url, "username": "p"}],
                 [{"inputUrl": url, "url": url, "error": "not_found", "errorDescription": "Page not found"}],
                 [{"url": url, "errorDescription": "Empty or private data for provided input"}]):
        a, _, resp = _through("social.post", {"url": url}, rows)
        outcome = a.classify("social.post", resp)
        assert outcome.kind == "no_match" and outcome.billable is False, rows

    post = {"id": "3191558391", "shortCode": "CxHCzO2MjP-", "url": url, "caption": "Golden hour",
            "ownerUsername": "natgeo", "ownerFullName": "National Geographic", "likesCount": 5120,
            "commentsCount": 88, "timestamp": "2023-09-15T12:00:00.000Z"}
    other = {**post, "id": "1", "shortCode": "OTHERCODE", "url": "https://www.instagram.com/p/OTHERCODE/", "caption": "not this one"}
    a, _, resp = _through("social.post", {"url": "https://instagram.com/natgeo/p/CxHCzO2MjP-/?igsh=abc"}, [other, post])
    assert a.classify("social.post", resp).kind == "succeeded"
    out = a.normalize("social.post", resp)["post"]
    assert out["id"] == "3191558391" and out["text"] == "Golden hour" and out["author_handle"] == "natgeo"
    assert out["engagement"]["likes"] == 5120 and out["created_at"].startswith("2023-09-15T12:00:00")

    items = [{"shortCode": "C1", "url": "https://www.instagram.com/p/C1/", "caption": "hi", "ownerUsername": "studio.b"},
             {"url": "https://www.instagram.com/private.one/", "error": "no_items", "errorDescription": "Empty or private data"}]
    a = ApifyAdapter(0)
    assert [p["id"] for p in a.normalize("social.posts", _resp(200, {"items": items}))["posts"]] == ["C1"]
    assert a.classify("social.posts", _resp(200, {"items": items[1:]})).kind == "no_match"














def test_web_search_actor_gets_a_short_time_cap(monkeypatch):
    from app.adapters import apify

    seen = {}

    def fake_run_actor(token, actor, actor_input, cap_usd, timeout_s=apify.SYNC_TIMEOUT_S):
        seen[actor_input.get("queries") or actor_input.get("startUrls", [{}])[0].get("url")] = timeout_s
        return _resp(200, {"items": [], "run": {}})

    monkeypatch.setattr(apify, "run_actor", fake_run_actor)
    apify.ApifyAdapter(11_000).execute("web.search", {"query": "diu space autonomy", "limit": 5}, None)
    apify.ApifyAdapter(11_000).execute("web.scrape", {"url": "https://example.com/pricing"}, None)
    assert seen == {"diu space autonomy": 60, "https://example.com/pricing": apify.SYNC_TIMEOUT_S}


def test_run_actor_sends_the_cap_to_apify(monkeypatch):
    from app.adapters import apify

    calls = []

    class R:
        status_code = 200
        content = b"[]"

        def __init__(self, data):
            self._data = data

        def json(self):
            return self._data

    def post(url, params=None, json=None, timeout=None):
        calls.append(params)
        return R({"data": {"id": "run1", "status": "TIMED-OUT"}})

    monkeypatch.setattr(apify.httpx, "post", post)
    monkeypatch.setattr(apify.httpx, "get", lambda *a, **k: R({"data": {"id": "run1", "status": "TIMED-OUT"}}))
    resp = apify.run_actor("t", "apify~google-search-scraper", {"queries": "q"}, None, timeout_s=60)
    assert calls[0]["timeout"] == 60 and calls[0]["waitForFinish"] == 60
    assert resp.status_code == 408


from app.adapters import apify

def _reddit_fallback_runs(monkeypatch, first, second):
    calls = []

    def fake_run_actor(token, actor, actor_input, cap_usd, timeout_s=apify.SYNC_TIMEOUT_S):
        calls.append((actor, actor_input, cap_usd, timeout_s))
        return first if len(calls) == 1 else second
    monkeypatch.setattr(apify, "run_actor", fake_run_actor)
    return calls


FALLBACK_POST = {"type": "post", "id": "1xbc4sm", "title": "What's your favorite CRM software?", "author": "edge",
                 "subreddit": "CRMSoftware", "score": 37, "numComments": 92, "createdAt": "2026-10-21T03:10:19.059Z",
                 "url": "https://www.reddit.com/r/CRMSoftware/comments/1xbc4sm/x/", "selfText": "So many options."}




def test_reddit_search_with_posts_never_runs_the_second_actor(monkeypatch):
    a = ApifyAdapter(0)
    found = _resp(200, {"items": [{"dataType": "post", "id": "t3_1", "url": "https://www.reddit.com/r/x/comments/1/x", "title": "t"}]})
    calls = _reddit_fallback_runs(monkeypatch, found, _resp(200, {"items": [FALLBACK_POST]}))
    a.execute("social.search", {"platform": "reddit", "query": "q"}, None)
    assert len(calls) == 1


def test_reddit_search_stays_a_miss_when_both_actors_are_empty_or_the_second_fails(monkeypatch):
    a = ApifyAdapter(0)
    empty = _resp(200, {"items": [], "run": {"id": "r1", "status": "SUCCEEDED"}})
    for second in (_resp(200, {"items": [], "run": {"id": "r2"}}), _resp(502, {"error": "apify run failed"})):
        _reddit_fallback_runs(monkeypatch, empty, second)
        resp = a.execute("social.search", {"platform": "reddit", "query": "zzqx"}, None)
        assert a.classify("social.search", resp).kind == "no_match"


def test_other_platforms_and_capabilities_never_run_the_reddit_fallback(monkeypatch):
    a = ApifyAdapter(0)
    calls = _reddit_fallback_runs(monkeypatch, _resp(200, {"items": []}), _resp(200, {"items": [FALLBACK_POST]}))
    a.execute("social.search", {"platform": "x", "query": "q"}, None)
    a.execute("social.posts", {"platform": "reddit", "handle": "r/sales"}, None)
    assert len(calls) == 2 and apify.REDDIT_SEARCH_FALLBACK not in [c[0] for c in calls]
