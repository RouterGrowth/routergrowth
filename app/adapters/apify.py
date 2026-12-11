"""Live Apify adapter (2026-09-01): full growth coverage."""

from .social_media import avatar_url

import html
import re
import time
import unicodedata
from datetime import datetime, timezone
from urllib.parse import quote_plus

import httpx

from .. import search_filters
from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import FLOOR_MICRO, per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret, parse_json
from .links import company_domain, email_in, own_domain, own_links
from . import apify_people

APIFY_BASE = "https://api.apify.com/v2"
SYNC_TIMEOUT_S = 180
APIFY_WAIT_S = 60
TIMEOUT_S_BY_CAPABILITY = {"web.search": 60}
DEFAULT_LIMIT = 5
DEFAULT_LIMITS = {"ads.search": 20, "local.places": 20, "company.search": 10,
                  "people.search": 25, "company.jobs": 20,
                  "social.profile_search": 10, "social.followers": 25}
MAX_LIMITS = {"social.profile_search": 100, "social.followers": 1000}



def _limit(capability: str, p: dict) -> int:
    return int(p.get("limit") or DEFAULT_LIMITS.get(capability, DEFAULT_LIMIT))


def _host(url: str) -> str:
    return str(url).lower().split("//")[-1].split("/")[0].split("?")[0] \
        .removeprefix("www.").removeprefix("m.")


def _registrable(host: str) -> str:
    """example.com for jobs.example.com; example.co.uk keeps its three labels."""
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "ac", "gov", "edu"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _x_posts_input(p: dict) -> dict:
    return {"twitterHandles": [p["handle"].lstrip("@")],
            "maxItems": int(p.get("limit") or DEFAULT_LIMIT), "sort": "Latest"}


def _x_profile_input(p: dict) -> dict:
    """The profile is the author of the latest post: one item is enough, and
    the actor bills per item."""
    return {**_x_posts_input(p), "maxItems": 1}


def _reddit_posts_input(p: dict) -> dict:
    sub = p["handle"].removeprefix("r/")
    return {"startUrls": [{"url": f"https://www.reddit.com/r/{sub}/"}],
            "maxItems": int(p.get("limit") or DEFAULT_LIMIT),
            "maxPostCount": int(p.get("limit") or DEFAULT_LIMIT),
            "skipComments": True}


def _linkedin_target_url(handle: str) -> str:
    handle = str(handle).strip()
    if handle.startswith("http"):
        return handle
    if handle.startswith("company/"):
        return f"https://www.linkedin.com/{handle.strip('/')}/"
    return f"https://www.linkedin.com/in/{handle.strip('/')}/"


def _is_linkedin_company(handle: str) -> bool:
    return "/company/" in _linkedin_target_url(handle)


def _linkedin_posts_actor(p: dict) -> str:
    """People and company pages need different harvestapi actors."""
    return ("harvestapi~linkedin-company-posts" if _is_linkedin_company(p["handle"])
            else "harvestapi~linkedin-profile-posts")


def _linkedin_posts_input(p: dict) -> dict:
    """Both actors return a page's whole activity by default, and a plain
    repost comes back under its original writer: /in/noap/ answered with
    three posts by three other people (run audit, 2026-11-19), and
    social.profile read the first one's author as the profile. Reposts are
    left out; quote posts stay, the page wrote those."""
    return {"targetUrls": [_linkedin_target_url(p["handle"])],
            "maxPosts": int(p.get("limit") or DEFAULT_LIMIT), "includeReposts": False}


def _linkedin_profile_input(p: dict) -> dict:
    return {**_linkedin_posts_input(p), "maxPosts": 1}


def _instagram_posts_input(p: dict) -> dict:
    handle = p["handle"].lstrip("@")
    url = handle if handle.startswith("http") else f"https://www.instagram.com/{handle}/"
    return {"directUrls": [url], "resultsType": "posts",
            "resultsLimit": int(p.get("limit") or DEFAULT_LIMIT)}


def _instagram_profile_input(p: dict) -> dict:
    return {"usernames": [p["handle"].lstrip("@")]}


def _tiktok_posts_input(p: dict) -> dict:
    return {"profiles": [p["handle"].lstrip("@")],
            "resultsPerPage": int(p.get("limit") or DEFAULT_LIMIT),
            "excludePinnedPosts": True}


def _tiktok_profile_input(p: dict) -> dict:
    return {**_tiktok_posts_input(p), "resultsPerPage": 1}


def _youtube_posts_input(p: dict) -> dict:
    handle = p["handle"]
    if not handle.startswith("http"):
        handle = f"https://www.youtube.com/{handle if handle.startswith('@') else '@' + handle}"
    return {"startUrls": [{"url": handle}],
            "maxResults": int(p.get("limit") or DEFAULT_LIMIT)}


def _youtube_profile_input(p: dict) -> dict:
    return {**_youtube_posts_input(p), "maxResults": 1}


def _facebook_page_url(handle: str) -> str:
    handle = str(handle).strip().lstrip("@")
    return handle if handle.startswith("http") else f"https://www.facebook.com/{handle.strip('/')}/"


def _facebook_posts_input(p: dict) -> dict:
    return {"startUrls": [{"url": _facebook_page_url(p["handle"])}],
            "resultsLimit": int(p.get("limit") or DEFAULT_LIMIT)}


def _facebook_profile_input(p: dict) -> dict:
    return {"startUrls": [{"url": _facebook_page_url(p["handle"])}]}


def _facebook_ads_input(p: dict) -> dict:
    q = str(p["query"]).strip()
    if _is_facebook_url(q):
        url = q
    else:
        kind = "keyword_exact_phrase" if len(q.split()) > 1 else "keyword_unordered"
        url = ("https://www.facebook.com/ads/library/?active_status=active&ad_type=all"
               f"&country=ALL&q={quote_plus(q)}&search_type={kind}")
    return {"startUrls": [{"url": url}], "resultsLimit": int(p.get("limit") or 20)}


def _is_facebook_url(q: str) -> bool:
    return q.startswith("http") and _registrable(_host(q)) == "facebook.com"


def _name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def _meta_advertiser_ads(payload: dict, rows: list[dict]) -> list[dict]:
    """Rows tagged with how they matched the query. A keyword search also
    returns other advertisers whose copy uses the words ("Invisible
    Technologies" brought Hitachi microscope ads): when some rows come from an
    advertiser named like the query (or its domain label), keep only those."""
    q = str(payload.get("query") or "").strip()
    if _is_facebook_url(q):
        return [{**it, "_match": "advertiser"} for it in rows]
    want = _name_key(_host(q).split(".")[0] if _looks_like_domain(q) else q)
    if len(want) < 3:
        return [{**it, "_match": "keyword"} for it in rows]

    def named(it: dict) -> bool:
        have = _name_key(_first(it, "pageName") or _first(it.get("snapshot") or {}, "pageName") or "")
        return len(have) >= 3 and (want in have or have in want)
    own = [it for it in rows if named(it)]
    if own:
        return [{**it, "_match": "advertiser"} for it in own]
    return [{**it, "_match": "keyword"} for it in rows]


_DOMAIN_RE = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")


def _looks_like_domain(q: str) -> bool:
    return bool(_DOMAIN_RE.match(_host(q)))


def _google_ads_input(p: dict) -> dict:
    q = str(p["query"]).strip()
    if q.startswith("https://adstransparency.google.com/"):
        url = q
    else:
        url = f"https://adstransparency.google.com/?region=anywhere&domain={quote_plus(_host(q))}"
    return {"startUrls": [{"url": url}], "resultsLimit": _limit("ads.search", p),
            "skipDetails": False, "ocr": True}


def _google_search_input(p: dict) -> dict:
    q = p.get("keyword") or p.get("query") or ""
    inp = {"queries": q, "maxPagesPerQuery": 1,
           "resultsPerPage": min(int(p.get("limit") or 10), 100)}
    lang = str(p.get("language") or "").lower()
    if len(lang) == 2:
        inp["languageCode"] = lang
    return inp


def _web_search_input(p: dict) -> dict:
    return _google_search_input({**p, "keyword": None, "query": search_filters.google_query(p)})


def _web_scrape_input(p: dict) -> dict:
    return {"startUrls": [{"url": p["url"]}], "maxCrawlPages": 1,
            "crawlerType": "cheerio"}


def _x_search_input(p: dict) -> dict:
    return {"searchTerms": [p["query"]], "maxItems": int(p.get("limit") or DEFAULT_LIMIT),
            "sort": "Latest"}


LINKEDIN_POSTED_WITHIN = ("24h", "week", "month", "3months", "6months", "year")


def _linkedin_search_input(p: dict) -> dict:
    inp = {"searchQueries": [p["query"]], "maxPosts": int(p.get("limit") or DEFAULT_LIMIT)}
    if p.get("sort") in ("relevance", "date"):
        inp["sortBy"] = p["sort"]
    if p.get("posted_within") in LINKEDIN_POSTED_WITHIN:
        inp["postedLimit"] = p["posted_within"]
    return inp


def _reddit_search_input(p: dict) -> dict:
    return {"queries": [str(p["query"])], "maxPosts": int(p.get("limit") or DEFAULT_LIMIT),
            "scrapeComments": False, "sort": "relevance", "timeframe": p.get("timeframe", "all")}


REDDIT_SEARCH_FALLBACK = "automation-lab~reddit-scraper"
REDDIT_SEARCH_FALLBACK_TIMEOUT_S = 90


def _reddit_search_fallback_input(p: dict) -> dict:
    return {"searchQuery": str(p["query"]), "sort": "relevance", "timeFilter": p.get("timeframe", "all"),
            "maxPostsPerSource": int(p.get("limit") or DEFAULT_LIMIT), "includeComments": False}


def _reddit_search_fallback_items(items: list) -> list:
    """The fallback actor's posts under the field names the search actor uses."""
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or it.get("type") not in (None, "post"):
            continue
        sub = str(it.get("subreddit") or "").removeprefix("r/")
        out.append({**it, "dataType": "post", "body": it.get("selfText") or "",
                    "numberOfComments": it.get("numComments"), "upVotes": it.get("score"),
                    "username": it.get("author") if isinstance(it.get("author"), str) else "",
                    "communityName": f"r/{sub}" if sub else ""})
    return out


def _youtube_search_input(p: dict) -> dict:
    return {"searchQueries": [p["query"]], "maxResults": int(p.get("limit") or DEFAULT_LIMIT),
            "maxResultsShorts": 0, "maxResultStreams": 0}


def _tiktok_search_input(p: dict) -> dict:
    return {"searchQueries": [p["query"]], "resultsPerPage": int(p.get("limit") or DEFAULT_LIMIT),
            "searchSection": "/video"}


def _instagram_search_input(p: dict) -> dict:
    return {"hashtags": [str(p["query"]).lstrip("#").replace(" ", "")],
            "resultsLimit": int(p.get("limit") or DEFAULT_LIMIT), "resultsType": "posts"}


def _facebook_search_input(p: dict) -> dict:
    return {"query": p["query"], "search_type": "posts",
            "max_posts": int(p.get("limit") or DEFAULT_LIMIT), "recent_posts": True}


def _youtube_comments_input(p: dict) -> dict:
    return {"startUrls": [{"url": p["url"]}], "maxComments": int(p.get("limit") or DEFAULT_LIMIT)}


def _tiktok_comments_input(p: dict) -> dict:
    return {"postURLs": [p["url"]], "commentsPerPost": int(p.get("limit") or DEFAULT_LIMIT),
            "maxRepliesPerComment": 0}


def _instagram_comments_input(p: dict) -> dict:
    return {"directUrls": [p["url"]], "resultsLimit": int(p.get("limit") or DEFAULT_LIMIT)}


def _linkedin_comments_input(p: dict) -> dict:
    return {"posts": [p["url"]], "maxItems": int(p.get("limit") or DEFAULT_LIMIT),
            "scrapeReplies": False}


def _reddit_comments_input(p: dict) -> dict:
    n = int(p.get("limit") or DEFAULT_LIMIT)
    return {"startUrls": [{"url": p["url"]}], "skipComments": False, "maxComments": n,
            "maxItems": n + 1, "maxPostCount": 1, "skipUserPosts": True, "skipCommunity": True}


def _gmaps_reviews_input(p: dict) -> dict:
    place = str(p["place"]).strip()
    inp = {"maxReviews": int(p.get("limit") or DEFAULT_LIMIT), "reviewsSort": "newest",
           "language": str(p.get("language") or "en")}
    if place.startswith("http"):
        inp["startUrls"] = [{"url": place}]
    else:
        inp["placeIds"] = [place]
    return inp


def _yelp_reviews_input(p: dict) -> dict:
    inp = {"startUrls": [{"url": str(p["place"]).strip()}],
           "maxReviewsPerUrl": int(p.get("limit") or DEFAULT_LIMIT)}
    lang = str(p.get("language") or "").lower()
    if len(lang) == 2:
        inp["language"] = lang
    return inp


def _gmaps_places_input(p: dict) -> dict:
    inp = {"searchStringsArray": [str(p["query"]).strip()],
           "maxCrawledPlacesPerSearch": _limit("local.places", p),
           "language": str(p.get("language") or "en")[:2].lower() or "en",
           "maxReviews": 0, "maxImages": 0, "maxQuestions": 0,
           "scrapePlaceDetailPage": False, "skipClosedPlaces": False}
    if p.get("location"):
        inp["locationQuery"] = str(p["location"]).strip()
    return inp


def _linkedin_person_input(p: dict) -> dict:
    return {"queries": [str(p["profile_url"]).strip()]}


def _linkedin_company_input(p: dict) -> dict:
    li = str(p.get("linkedin_url") or "").strip()
    if "linkedin.com/company/" in li:
        return {"companies": [li]}
    return {"searches": [_registrable(_host(p["domain"])).split(".")[0]]}


def _linkedin_company_search_input(p: dict) -> dict:
    inp = {"searchQuery": str(p["query"]).strip(), "maxItems": _limit("company.search", p),
           "scraperMode": "full"}
    if p.get("location"):
        inp["locations"] = [str(p["location"]).strip()]
    sizes = [h for h in p.get("headcount") or [] if h in HEADCOUNT_CODES]
    if sizes:
        inp["companySize"] = sizes
    industries = [str(i).strip() for i in p.get("industries") or [] if str(i).strip()]
    if industries:
        inp["searchQuery"] = " ".join([inp["searchQuery"], *industries])
    return inp


_TWEET_ID = re.compile(r"/status(?:es)?/(\d+)")


def _tweet_id(url) -> str | None:
    """The tweet ID in an X or Twitter status URL (or a bare ID)."""
    text = str(url or "").strip()
    if text.isdigit():
        return text
    m = _TWEET_ID.search(text)
    return m.group(1) if m else None


def _bare_handle(handle) -> str:
    """@name, a profile URL or a TikTok /@name URL, as the bare account name."""
    h = str(handle or "").strip()
    if h.startswith("http"):
        path = [s for s in h.split("//", 1)[-1].split("?")[0].split("/")[1:] if s]
        h = path[0] if path else ""
    return h.lstrip("@").strip()


def _x_post_input(p: dict) -> dict:
    url = str(p["url"]).strip().split("?")[0]
    if not url.startswith("http"):
        url = f"https://x.com/i/status/{_tweet_id(url)}"
    return {"startUrls": [url], "maxItems": 1}


def _reddit_post_input(p: dict) -> dict:
    return {"postUrl": str(p["url"]).strip(), "maxCommentsPerPost": 1, "sort": "top"}


def _linkedin_post_input(p: dict) -> dict:
    return {"post_urls": [str(p["url"]).strip()]}


def _instagram_post_input(p: dict) -> dict:
    return {"directUrls": [str(p["url"]).strip()], "resultsType": "posts", "resultsLimit": 1}


def _tiktok_post_input(p: dict) -> dict:
    return {"postURLs": [str(p["url"]).strip()], "resultsPerPage": 1}


def _youtube_video_input(p: dict) -> dict:
    return {"startUrls": [{"url": str(p["url"]).strip()}], "maxResults": 1}


def _facebook_post_input(p: dict) -> dict:
    return {"startUrls": [{"url": str(p["url"]).strip()}], "resultsLimit": 1}


def _x_profile_search_input(p: dict) -> dict:
    return {"searchTerms": [str(p["query"]).strip()], "maxItems": max(_limit("social.profile_search", p), 5),
            "getFollowers": False, "getFollowing": False, "getRetweeters": False}


def _instagram_profile_search_input(p: dict) -> dict:
    return {"search": str(p["query"]).replace(",", " ").strip(), "searchType": "user",
            "searchLimit": _limit("social.profile_search", p)}


def _tiktok_profile_search_input(p: dict) -> dict:
    return {"searchQueries": [str(p["query"]).strip()], "maxProfilesPerQuery": _limit("social.profile_search", p)}


def _youtube_profile_search_input(p: dict) -> dict:
    n = _limit("social.profile_search", p)
    return {"discoveryMode": "both", "searchTerms": [str(p["query"]).strip()],
            "maxChannelsPerSearchTerm": n, "maxTotalResults": n}


def _following(p: dict) -> bool:
    return str(p.get("direction") or "followers").lower() == "following"


def _x_followers_input(p: dict) -> dict:
    return {"twitterHandles": [_bare_handle(p["handle"])], "getFollowers": not _following(p),
            "getFollowing": _following(p), "getRetweeters": False,
            "maxItems": max(_limit("social.followers", p) + 1, 5)}


def _instagram_followers_input(p: dict) -> dict:
    return {"usernames": [_bare_handle(p["handle"])],
            "dataToScrape": "following" if _following(p) else "followers",
            "resultsLimit": _limit("social.followers", p)}


def _tiktok_followers_input(p: dict) -> dict:
    n = _limit("social.followers", p)
    return {"profiles": [_bare_handle(p["handle"])],
            "maxFollowersPerProfile": 0 if _following(p) else n,
            "maxFollowingPerProfile": n if _following(p) else 0}


YOUTUBE_SUBTITLE_LANGUAGES = {"any", "en", "de", "es", "fr", "it", "ja", "ko", "nl", "pt", "ru"}
INSTAGRAM_TRANSCRIPT_LANGUAGES = {"auto", "en", "es", "pt", "fr", "de", "it", "nl", "hi", "ar", "ja", "ko", "zh",
                                  "ru", "tr", "id", "vi", "th", "pl", "uk"}
INSTAGRAM_TRANSCRIPT_MAX_SECONDS = 120


def _youtube_transcript_input(p: dict) -> dict:
    lang = str(p.get("language") or "any").lower()
    return {"startUrls": [{"url": str(p["url"]).strip()}], "maxResults": 1,
            "transcriptionAndSubtitle": "ALWAYS_SUBTITLES", "subtitlesFormat": "srt",
            "subtitlesLanguage": lang if lang in YOUTUBE_SUBTITLE_LANGUAGES else "any"}


def _tiktok_transcript_input(p: dict) -> dict:
    return {"videos": [str(p["url"]).strip()]}


def _instagram_transcript_input(p: dict) -> dict:
    lang = str(p.get("language") or "auto").lower()
    return {"reelUrls": [str(p["url"]).strip()], "transcriptionMode": "captions-first",
            "language": lang if lang in INSTAGRAM_TRANSCRIPT_LANGUAGES else "auto",
            "translateToEnglish": False, "includeMetadata": True,
            "maximumVideoDurationSeconds": INSTAGRAM_TRANSCRIPT_MAX_SECONDS}


def _instagram_contact_input(p: dict) -> dict:
    return {"usernames": [_bare_handle(p["handle"])], "onlyWithContact": True}


def _youtube_contact_input(p: dict) -> dict:
    h = str(p["handle"]).strip()
    if not h.startswith("http") and not h.startswith("UC") and not h.startswith("@"):
        h = "@" + h
    return {"urls": [h], "scanLinkedWebsites": True, "validateEmails": False}


def _facebook_contact_input(p: dict) -> dict:
    return {"startUrls": [{"url": _facebook_page_url(p["handle"])}]}


def _gmaps_place_input(p: dict) -> dict:
    place = str(p["place"]).strip()
    inp = {"maxCrawledPlacesPerSearch": 1, "language": str(p.get("language") or "en")[:2].lower() or "en",
           "maxReviews": 0, "maxImages": 0, "maxQuestions": 0, "scrapePlaceDetailPage": False,
           "scrapeContacts": bool(p.get("contacts"))}
    if place.startswith("http"):
        inp["startUrls"] = [{"url": place}]
    else:
        inp["placeIds"] = [place]
    return inp


def _x_replies_input(p: dict) -> dict:
    return {"tweetIds": [_tweet_id(p["url"])], "maxItems": int(p.get("limit") or DEFAULT_LIMIT)}


URL_HOSTS = {"youtube.com": "youtube", "youtu.be": "youtube", "tiktok.com": "tiktok",
             "instagram.com": "instagram", "linkedin.com": "linkedin",
             "reddit.com": "reddit", "redd.it": "reddit",
             "x.com": "x", "twitter.com": "x",
             "facebook.com": "facebook", "fb.com": "facebook", "fb.watch": "facebook"}


def _platform_from_url(url: str) -> str | None:
    host = _host(url)
    for suffix, platform in URL_HOSTS.items():
        if host == suffix or host.endswith("." + suffix):
            return platform
    return None


def _review_platform(place: str) -> str | None:
    """Google Maps (URL or place ID) or Yelp, from the place field."""
    place = str(place).strip()
    if not place.startswith("http"):
        return "google_maps"
    labels = _host(place).split(".")
    for name, platform in (("yelp", "yelp"), ("google", "google_maps"), ("goo", "google_maps")):
        if name in labels:
            return platform
    return None


ACTORS: dict[str, dict[str, tuple]] = {
    "social.posts": {
        "x": ("apidojo~tweet-scraper", _x_posts_input),
        "twitter": ("apidojo~tweet-scraper", _x_posts_input),
        "reddit": ("trudax~reddit-scraper-lite", _reddit_posts_input),
        "linkedin": (_linkedin_posts_actor, _linkedin_posts_input),
        "instagram": ("apify~instagram-scraper", _instagram_posts_input),
        "tiktok": ("clockworks~tiktok-scraper", _tiktok_posts_input),
        "youtube": ("streamers~youtube-scraper", _youtube_posts_input),
        "facebook": ("apify~facebook-posts-scraper", _facebook_posts_input),
    },
    "social.profile": {
        "x": ("apidojo~tweet-scraper", _x_profile_input),
        "twitter": ("apidojo~tweet-scraper", _x_profile_input),
        "instagram": ("apify~instagram-profile-scraper", _instagram_profile_input),
        "tiktok": ("clockworks~tiktok-scraper", _tiktok_profile_input),
        "linkedin": ("harvestapi~linkedin-profile-posts", _linkedin_profile_input),
        "youtube": ("streamers~youtube-scraper", _youtube_profile_input),
        "facebook": ("apify~facebook-pages-scraper", _facebook_profile_input),
    },
    "ads.search": {
        "*": ("apify~facebook-ads-scraper", _facebook_ads_input),
        "meta": ("apify~facebook-ads-scraper", _facebook_ads_input),
        "google": ("silva95gustavo~google-ads-scraper", _google_ads_input),
    },
    "seo.serp": {
        "*": ("apify~google-search-scraper", _google_search_input),
    },
    "web.search": {
        "*": ("apify~google-search-scraper", _web_search_input),
    },
    "web.scrape": {
        "*": ("apify~website-content-crawler", _web_scrape_input),
    },
    "social.search": {
        "x": ("apidojo~tweet-scraper", _x_search_input),
        "twitter": ("apidojo~tweet-scraper", _x_search_input),
        "linkedin": ("harvestapi~linkedin-post-search", _linkedin_search_input),
        "reddit": ("fatihtahta~reddit-scraper-search-fast", _reddit_search_input),
        "youtube": ("streamers~youtube-scraper", _youtube_search_input),
        "tiktok": ("clockworks~tiktok-scraper", _tiktok_search_input),
        "instagram": ("apify~instagram-hashtag-scraper", _instagram_search_input),
        "facebook": ("danek~facebook-search-ppr", _facebook_search_input),
    },
    "social.comments": {
        "youtube": ("streamers~youtube-comments-scraper", _youtube_comments_input),
        "tiktok": ("clockworks~tiktok-comments-scraper", _tiktok_comments_input),
        "instagram": ("apify~instagram-comment-scraper", _instagram_comments_input),
        "linkedin": ("harvestapi~linkedin-post-comments", _linkedin_comments_input),
        "reddit": ("trudax~reddit-scraper-lite", _reddit_comments_input),
    },
    "reviews.search": {
        "*": ("compass~google-maps-reviews-scraper", _gmaps_reviews_input),
        "google_maps": ("compass~google-maps-reviews-scraper", _gmaps_reviews_input),
        "yelp": ("tri_angle~yelp-review-scraper", _yelp_reviews_input),
    },
    "local.places": {
        "*": ("compass~crawler-google-places", _gmaps_places_input),
    },
    "person.enrich": {
        "*": ("harvestapi~linkedin-profile-scraper", _linkedin_person_input),
    },
    "company.enrich": {
        "*": ("harvestapi~linkedin-company", _linkedin_company_input),
    },
    "company.search": {
        "*": ("harvestapi~linkedin-company-search", _linkedin_company_search_input),
    },
}

ALIASES = {"twitter"}

HEADCOUNT_CODES = {"1-10": "B", "11-50": "C", "51-200": "D", "201-500": "E", "501-1000": "F",
                   "1001-5000": "G", "5001-10000": "H", "10001+": "I"}
SENIORITY_CODES = {"entry": ["110"], "senior": ["120"], "manager": ["200", "210"],
                   "director": ["220"], "vp": ["300"], "cxo": ["310"],
                   "partner": ["320"], "owner": ["320"]}


def _people_search_input(p: dict) -> dict:
    inp: dict = {"maxItems": int(p.get("limit") or DEFAULT_LIMITS["people.search"]),
                 "profileScraperMode": "Short" if str(p.get("detail") or "full").lower() == "short" else "Full"}
    query_bits = [str(p.get("query") or "").strip()]
    if p.get("titles"):
        inp["currentJobTitles"] = [str(t) for t in p["titles"]]
    if p.get("locations"):
        inp["locations"] = [str(loc) for loc in p["locations"]]
    if p.get("companies"):
        urls = [apify_people.company_url(c) for c in p["companies"]]
        if not all(urls):
            raise err("invalid_request", "Resolve companies to LinkedIn URLs before building the people search.")
        inp["currentCompanies"] = urls
    if p.get("company_headcount"):
        codes = [HEADCOUNT_CODES[h] for h in p["company_headcount"] if h in HEADCOUNT_CODES]
        if codes:
            inp["companyHeadcount"] = codes
    if p.get("seniority"):
        ids = list(dict.fromkeys(code for level in p["seniority"]
                                 for code in SENIORITY_CODES.get(level, [])))
        if ids:
            inp["seniorityLevelIds"] = ids
    if p.get("industries"):
        query_bits += [str(i) for i in p["industries"]]
    query = " ".join(b for b in query_bits if b).strip()
    if query:
        inp["searchQuery"] = query
    return inp


_JOB_OPERATORS = re.compile(r'"|\(|\)|\b(?:OR|AND|NOT)\b')
_SMART_QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u201e": '"'})
_QUERY_TOKEN = re.compile(r'"([^"]*)"?|(\()|(\))|([^\s"()]+)')
_TITLE_STOPWORDS = frozenset("a an and d de des du en et for in l la le les of the to".split())

LINKEDIN_GEO_IDS = {
    **dict.fromkeys(("united kingdom", "uk", "u.k.", "great britain", "britain"), "101165590"),
    **dict.fromkeys(("us", "usa", "u.s.", "u.s.a."), "103644278"),
    **dict.fromkeys(("european union", "eu"), "91000000"),
    "europe": "100506914",
    "emea": "91000007",
    **dict.fromkeys(("apac", "asia pacific", "asia-pacific"), "91000003"),
    **dict.fromkeys(("worldwide", "global", "anywhere"), "92000000"),
}


def _job_title_query(query) -> str:
    """The keywords LinkedIn gets: a multi-word title as an exact phrase, unless
    the caller already wrote quotes or boolean operators (OR, AND, NOT, brackets)."""
    q = " ".join(str(query or "").translate(_SMART_QUOTES).split())
    if " " not in q or _JOB_OPERATORS.search(q):
        return q
    return f'"{q}"'


def _geo_id(location) -> str | None:
    return LINKEDIN_GEO_IDS.get(" ".join(str(location or "").lower().split()))


def _title_words(text) -> list[str]:
    """Lowercase words without accents: "Ingénieure / Ingénieur" -> ingenieure, ingenieur."""
    s = unicodedata.normalize("NFKD", str(text or ""))
    return re.findall(r"[^\W_]+", "".join(c for c in s if not unicodedata.combining(c)).lower())


def _word_in(word: str, words: set[str]) -> bool:
    """The word, or its plural either way (manager/managers, process/processes)."""
    return (word in words or word + "s" in words or word + "es" in words
            or (word.endswith("s") and word[:-1] in words) or (word.endswith("es") and word[:-2] in words))


def _parse_title_query(q: str) -> tuple:
    """A LinkedIn boolean query as a tree: ("or"|"and", [nodes]), ("phrase"|"word", text), ("not", node).
    NOT binds tightest, then AND (also implied between terms), then OR; unmatched brackets are ignored."""
    toks, depth = [], 0
    for phrase, lp, rp, bare in _QUERY_TOKEN.findall(q):
        if lp:
            depth += 1
            toks.append(("(", ""))
        elif rp:
            if depth:
                depth -= 1
                toks.append((")", ""))
        elif bare in ("OR", "AND", "NOT"):
            toks.append((bare, ""))
        elif bare:
            toks.append(("word", bare))
        else:
            toks.append(("phrase", phrase))
    pos = 0

    def any_of() -> tuple:
        nonlocal pos
        parts = [all_of()]
        while pos < len(toks) and toks[pos][0] == "OR":
            pos += 1
            parts.append(all_of())
        parts = [p for p in parts if p != ("and", [])]
        return ("or", parts) if len(parts) > 1 else (parts[0] if parts else ("and", []))

    def all_of() -> tuple:
        nonlocal pos
        parts = []
        while pos < len(toks) and toks[pos][0] not in ("OR", ")"):
            if toks[pos][0] == "AND":
                pos += 1
                continue
            parts.append(term())
        return ("and", parts)

    def term() -> tuple:
        nonlocal pos
        kind, text = toks[pos]
        pos += 1
        if kind == "NOT":
            return ("not", term() if pos < len(toks) and toks[pos][0] not in ("OR", ")") else ("and", []))
        if kind == "(":
            node = any_of()
            if pos < len(toks) and toks[pos][0] == ")":
                pos += 1
            return node
        return (kind, text)

    return any_of()


def _has_phrase(node: tuple) -> bool:
    if node[0] == "phrase":
        return True
    return node[0] in ("and", "or") and any(_has_phrase(c) for c in node[1])


def _title_matches(node: tuple, words: set[str]) -> bool:
    """Whether a posting title carries the query. Quoted phrases and bare words
    must all be in the title, in any order; a bare word ANDed with a quoted phrase
    is context the posting text may carry instead ("asset manager" solar), and
    NOT is left to LinkedIn, which already applied it to the whole posting."""
    kind, val = node
    if kind in ("phrase", "word"):
        return all(_word_in(w, words) for w in _title_words(val) if w not in _TITLE_STOPWORDS)
    if kind == "not":
        return True
    if kind == "or":
        return any(_title_matches(c, words) for c in val)
    return all(_title_matches(c, words) for c in ([c for c in val if _has_phrase(c)] or val))


def _titled_jobs(payload: dict, items: list) -> list:
    """The postings whose title carries the query; all of them without a query."""
    query = _job_title_query(payload.get("query"))
    if not query:
        return items
    want = _parse_title_query(query)
    return [it for it in items if isinstance(it, dict) and _title_matches(want, set(_title_words(it.get("title"))))]


def _company_jobs_input(p: dict) -> dict:
    inp: dict = {"maxItems": int(p.get("limit") or DEFAULT_LIMITS["company.jobs"]), "sortBy": "date"}
    if p.get("company"):
        inp["company"] = [str(p["company"])]
    query = _job_title_query(p.get("query"))
    if query:
        inp["jobTitles"] = [query]
    if p.get("location"):
        geo = _geo_id(p["location"])
        if geo:
            inp["geoIds"] = [geo]
        else:
            inp["locations"] = [str(p["location"])]
    posted = str(p.get("posted_within") or "").lower()
    if posted in ("24h", "week", "month", "hour"):
        inp["postedLimit"] = posted
    return inp


ACTORS["people.search"] = {"*": ("harvestapi~linkedin-profile-search", _people_search_input)}
ACTORS["company.jobs"] = {"*": ("harvestapi~linkedin-job-search", _company_jobs_input)}

ACTORS["social.comments"]["x"] = ("apidojo~twitter-replies-scraper", _x_replies_input)
ACTORS["social.comments"]["twitter"] = ACTORS["social.comments"]["x"]
ACTORS["social.post"] = {
    "x": ("apidojo~twitter-scraper-lite", _x_post_input),
    "twitter": ("apidojo~twitter-scraper-lite", _x_post_input),
    "reddit": ("clearpath~reddit-post-comments-bulk-scraper", _reddit_post_input),
    "linkedin": ("apimaestro~linkedin-post-detail", _linkedin_post_input),
    "instagram": ("apify~instagram-scraper", _instagram_post_input),
    "tiktok": ("clockworks~tiktok-scraper", _tiktok_post_input),
    "youtube": ("streamers~youtube-scraper", _youtube_video_input),
    "facebook": ("apify~facebook-posts-scraper", _facebook_post_input),
}
ACTORS["social.profile_search"] = {
    "x": ("apidojo~twitter-user-scraper", _x_profile_search_input),
    "twitter": ("apidojo~twitter-user-scraper", _x_profile_search_input),
    "instagram": ("apify~instagram-search-scraper", _instagram_profile_search_input),
    "tiktok": ("clockworks~tiktok-user-search-scraper", _tiktok_profile_search_input),
    "youtube": ("maximedupre~youtube-channel-search-scraper", _youtube_profile_search_input),
}
ACTORS["social.followers"] = {
    "x": ("apidojo~twitter-user-scraper", _x_followers_input),
    "twitter": ("apidojo~twitter-user-scraper", _x_followers_input),
    "instagram": ("apify~instagram-followers-following-scraper", _instagram_followers_input),
    "tiktok": ("clockworks~tiktok-followers-scraper", _tiktok_followers_input),
}
ACTORS["social.transcript"] = {
    "youtube": ("streamers~youtube-scraper", _youtube_transcript_input),
    "tiktok": ("scrape-creators~best-tiktok-transcripts-scraper", _tiktok_transcript_input),
    "instagram": ("scraping_solutions~instagram-reels-transcript-scraper-audio-to-text", _instagram_transcript_input),
}
ACTORS["social.contact"] = {
    "instagram": ("zaver.api~instagram-email-contact-extractor", _instagram_contact_input),
    "youtube": ("lurkapi~youtube-channel-email-scraper", _youtube_contact_input),
    "facebook": ("apify~facebook-pages-scraper", _facebook_contact_input),
}
ACTORS["local.place"] = {"*": ("compass~crawler-google-places", _gmaps_place_input)}


def actor_id(capability: str, platform: str, payload: dict | None = None) -> str:
    actor = ACTORS[capability][platform][0]
    return actor(payload or {}) if callable(actor) else actor


VERIFIED: set[tuple[str, str]] = {
    ("social.posts", "x"), ("social.posts", "twitter"), ("social.posts", "reddit"),
    ("social.posts", "linkedin"), ("social.posts", "instagram"), ("social.posts", "tiktok"),
    ("social.posts", "youtube"),
    ("social.profile", "x"), ("social.profile", "twitter"), ("social.profile", "instagram"),
    ("social.profile", "tiktok"), ("social.profile", "linkedin"), ("social.profile", "youtube"),
    ("ads.search", "*"), ("ads.search", "meta"),
    ("seo.serp", "*"), ("web.search", "*"), ("web.scrape", "*"),
    ("social.search", "x"), ("social.search", "twitter"), ("social.search", "linkedin"),
    ("social.search", "reddit"), ("social.search", "youtube"), ("social.search", "tiktok"),
    ("social.search", "instagram"), ("people.search", "*"), ("company.jobs", "*"),
    ("social.comments", "youtube"), ("social.comments", "tiktok"), ("social.comments", "instagram"),
    ("reviews.search", "*"), ("reviews.search", "google_maps"),
    ("social.posts", "facebook"), ("social.profile", "facebook"), ("social.search", "facebook"),
    ("social.comments", "linkedin"), ("ads.search", "google"),
    ("local.places", "*"), ("person.enrich", "*"), ("company.enrich", "*"), ("company.search", "*"),
    ("social.comments", "reddit"), ("reviews.search", "yelp"),
}


PRICING: dict[str, dict[str, dict[str, int]]] = {}

ACTOR_COST_USD: dict[str, dict[str, float]] = {
    "apidojo~tweet-scraper":               {"base": 0.0,   "per_result": 0.0},
    "fatihtahta~reddit-scraper-search-fast": {"base": 0.0, "per_result": 0.0},
    "automation-lab~reddit-scraper":         {"base": 0.0, "per_result": 0.0},
    "trudax~reddit-scraper-lite":          {"base": 0.0,  "per_result": 0.0},
    "harvestapi~linkedin-profile-posts":   {"base": 0.0, "per_result": 0.0},
    "harvestapi~linkedin-post-search":     {"base": 0.0, "per_result": 0.0},
    "apify~instagram-scraper":             {"base": 0.0,   "per_result": 0.0},
    "apify~instagram-profile-scraper":     {"base": 0.0,   "per_result": 0.0},
    "apify~instagram-hashtag-scraper":     {"base": 0.0,   "per_result": 0.0},
    "apify~instagram-comment-scraper":     {"base": 0.0,   "per_result": 0.0},
    "clockworks~tiktok-scraper":           {"base": 0.0, "per_result": 0.0},
    "clockworks~tiktok-comments-scraper":  {"base": 0.0,   "per_result": 0.0},
    "streamers~youtube-scraper":           {"base": 0.0,   "per_result": 0.0},
    "streamers~youtube-comments-scraper":  {"base": 0.0,   "per_result": 0.0},
    "apify~facebook-ads-scraper":          {"base": 0.0,   "per_result": 0.0},
    "apify~google-search-scraper":         {"base": 0.0, "per_result": 0.0},
    "apify~website-content-crawler":       {"base": 0.0,  "per_result": 0.0},
    "compass~google-maps-reviews-scraper": {"base": 0.0, "per_result": 0.0},
}

PEOPLE_PAGE_COST_USD, PEOPLE_FULL_COST_USD = 0.0, 0.0
PEOPLE_PAGE_PRICE = price(PEOPLE_PAGE_COST_USD)
PEOPLE_FULL_PER_RESULT = per_result(PEOPLE_FULL_COST_USD)
PEOPLE_SHORT_PER_RESULT = 0
ACTOR_COST_USD["harvestapi~linkedin-profile-search"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["harvestapi~linkedin-job-search"] = {"base": 0.0, "per_result": 0.0}

ACTOR_COST_USD["apify~facebook-pages-scraper"] = {"base": 0.00000, "per_result": 0.0}
ACTOR_COST_USD["apify~facebook-posts-scraper"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["compass~crawler-google-places"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["danek~facebook-search-ppr"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["harvestapi~linkedin-company"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["harvestapi~linkedin-company-posts"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["harvestapi~linkedin-company-search"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["harvestapi~linkedin-post-comments"] = {"base": 0.00000, "per_result": 0.0}
ACTOR_COST_USD["harvestapi~linkedin-profile-scraper"] = {"base": 0.00000, "per_result": 0.0}
ACTOR_COST_USD["silva95gustavo~google-ads-scraper"] = {"base": 0.0, "per_result": 0.0}
ACTOR_COST_USD["tri_angle~yelp-review-scraper"] = {"base": 0.0, "per_result": 0.0}

IG_TRANSCRIPT_RESULT_USD, IG_AUDIO_MINUTE_USD = 0.0, 0.0
IG_TRANSCRIPT_MINUTES_QUOTED = 2
YOUTUBE_EMAIL_FOUND_USD, YOUTUBE_EMAILS_QUOTED = 0.0, 2
MAPS_CONTACTS_USD = 0.0
ACTOR_COST_USD.update({
    "apidojo~twitter-scraper-lite": {"base": 0.0, "per_result": 0.0},
    "apidojo~twitter-replies-scraper": {"base": 0.0, "per_result": 0.0},
    "apidojo~twitter-user-scraper": {"base": 0.0, "per_result": 0.0},
    "clearpath~reddit-post-comments-bulk-scraper": {"base": 0.0, "per_result": 0.0},
    "apimaestro~linkedin-post-detail": {"base": 0.0, "per_result": 0.0},
    "apify~instagram-search-scraper": {"base": 0.0, "per_result": 0.0},
    "clockworks~tiktok-user-search-scraper": {"base": 0.0, "per_result": 0.0},
    "maximedupre~youtube-channel-search-scraper": {"base": 0.0, "per_result": 0.0},
    "apify~instagram-followers-following-scraper": {"base": 0.0, "per_result": 0.0},
    "clockworks~tiktok-followers-scraper": {"base": 0.0, "per_result": 0.0},
    "scrape-creators~best-tiktok-transcripts-scraper": {"base": 0.0, "per_result": 0.0},
    "scraping_solutions~instagram-reels-transcript-scraper-audio-to-text":
        {"base": IG_TRANSCRIPT_RESULT_USD + IG_AUDIO_MINUTE_USD * IG_TRANSCRIPT_MINUTES_QUOTED, "per_result": 0.0},
    "lurkapi~youtube-channel-email-scraper":
        {"base": 0.0 + YOUTUBE_EMAIL_FOUND_USD * YOUTUBE_EMAILS_QUOTED, "per_result": 0.0},
    "zaver.api~instagram-email-contact-extractor": {"base": 0.0, "per_result": 0.0},
})
CAP_ACTOR_COST_USD: dict[tuple[str, str], dict[str, float]] = {
    ("social.followers", "apidojo~twitter-user-scraper"): {"base": 0.0, "per_result": 0.0},
}


def _rate(capability: str, actor: str, payload: dict | None = None) -> dict[str, float] | None:
    """What one call of this actor costs for this capability and request."""
    rate = CAP_ACTOR_COST_USD.get((capability, actor)) or ACTOR_COST_USD.get(actor)
    if rate is not None and capability == "local.place" and (payload or {}).get("contacts"):
        rate = {**rate, "base": rate["base"] + MAPS_CONTACTS_USD}
    return rate

ACTOR_MIN_CAP_USD: dict[str, float] = {
    "trudax~reddit-scraper-lite": 0.0, "harvestapi~linkedin-profile-posts": 0.0,
    "harvestapi~linkedin-post-search": 0.0, "apify~instagram-scraper": 0.0,
    "apify~instagram-profile-scraper": 0.0, "apify~instagram-hashtag-scraper": 0.0,
    "apify~instagram-comment-scraper": 0.0, "clockworks~tiktok-scraper": 0.0,
    "streamers~youtube-comments-scraper": 0.0, "apify~facebook-ads-scraper": 0.0,
    "apify~google-search-scraper": 0.0, "harvestapi~linkedin-profile-search": 0.0,
    "harvestapi~linkedin-job-search": 0.0, "apify~facebook-posts-scraper": 0.0,
    "compass~crawler-google-places": 0.0, "harvestapi~linkedin-company": 0.0,
    "harvestapi~linkedin-company-posts": 0.0, "harvestapi~linkedin-post-comments": 0.0,
    "silva95gustavo~google-ads-scraper": 0.0,
    "apidojo~twitter-scraper-lite": 0.0, "apify~instagram-search-scraper": 0.0,
    "apify~instagram-followers-following-scraper": 0.0,
    "apidojo~tweet-scraper": 0.0,
}
UNCAPPED_ACTORS = {"apify~website-content-crawler"}


def charge_cap_usd(actor: str, capability: str, payload: dict) -> float | None:
    """The most the actor may spend on this call. The hold is the quote x the
    hold factor and the charge is cost x markup, so a cost up to the estimate x
    the hold factor still bills in full (the markup cancels out); the actor's
    own minimum wins when it is higher."""
    rate = _rate(capability, actor, payload)
    if rate is None or actor in UNCAPPED_ACTORS:
        return None
    n = _limit(capability, payload) if capability in _PER_RESULT_CAPS else 1
    est = rate["base"] + rate["per_result"] * n
    hold = get_settings().cost_plus_hold_factor_bps / 10_000
    return round(max(est * hold, ACTOR_MIN_CAP_USD.get(actor, 0.0)), 6)


def _display_payload(platform: str) -> dict:
    """A representative input for actors picked at runtime (LinkedIn posts:
    a profile, the pricier of the two), so the display table has a row."""
    return {"platform": platform, "handle": "in/someone", "query": "x"}


def _build_pricing() -> None:
    for cap, table in ACTORS.items():
        for key in table:
            try:
                rate = _rate(cap, actor_id(cap, key, _display_payload(key)))
            except Exception:
                rate = None
            if rate is None:
                continue
            PRICING.setdefault(cap, {})[key] = {"base": per_result(rate["base"]) if rate["base"] else 0,
                                                "per_result": per_result(rate["per_result"]),
                                                "minimum": FLOOR_MICRO}
    PRICING["people.search"] = {"*": {"base": PEOPLE_PAGE_PRICE, "per_result": PEOPLE_FULL_PER_RESULT,
                                      "minimum": FLOOR_MICRO}}


_build_pricing()

_PER_RESULT_CAPS = {"people.search", "company.jobs", "social.posts", "social.search", "social.comments", "reviews.search",
                    "local.places", "company.search", "ads.search", "social.profile_search", "social.followers"}
_DELIVERED_PRICED_CAPS = {"social.transcript", "social.contact"}


def _platform_key(capability: str, payload: dict) -> str | None:
    """Explicit platform must be wired; no platform falls back to "*" if wired."""
    platforms = ACTORS.get(capability, {})
    platform = str(payload.get("platform", "")).lower()
    if platform:
        return platform if platform in platforms else None
    return "*" if "*" in platforms else None


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _x_expanded(author: dict, key: str) -> list[str]:
    """X (apidojo tweet-scraper) ships every link as a t.co redirect with the
    expanded URL next to it: entities.url.urls is the profile's website field,
    entities.description.urls the links written in the bio."""
    ent = author.get("entities") if isinstance(author.get("entities"), dict) else {}
    block = ent.get(key) if isinstance(ent.get(key), dict) else {}
    return [u["expanded_url"] for u in block.get("urls") or []
            if isinstance(u, dict) and u.get("expanded_url")]


def _expand_tco(text: str, author: dict) -> str:
    """The bio with each t.co redirect replaced by the URL it points to, so the
    agent reads "CEO at coldiq.com", not a redirect it cannot follow."""
    ent = author.get("entities") if isinstance(author.get("entities"), dict) else {}
    block = ent.get("description") if isinstance(ent.get("description"), dict) else {}
    for u in block.get("urls") or []:
        if isinstance(u, dict) and u.get("url") and u.get("expanded_url"):
            text = text.replace(u["url"], u["expanded_url"])
    return text


def _profile_contact(author: dict, item: dict, bio: str, hints=()) -> dict:
    """Contact fields a social profile exposes, lifted the same way on every platform.

    Instagram: externalUrl / externalUrls, businessEmail / publicEmail, isBusinessAccount,
    businessCategoryName. TikTok: authorMeta.bioLink, profileUrl, commerceUserInfo.
    YouTube: channelUrl, channelDescriptionLinks, channelLocation. Facebook pages: website,
    email, categories. X / LinkedIn: the author URL. Only non-empty fields are returned so
    the base shape (name, handle, followers, bio, verified) stays unchanged.
    """
    site_links = _x_expanded(author, "url")
    raw_links = site_links + [author.get(k) for k in ("website", "externalUrl", "external_url", "bioLink", "bio_link", "websiteUrl",
                                                      "externalUrls", "external_urls", "bioLinks", "channelDescriptionLinks", "links")]
    out: dict = own_links(raw_links + _x_expanded(author, "description"), hints)
    if "domain" not in out and site_links and own_domain(site_links[0]):
        out["website"], out["domain"] = site_links[0], own_domain(site_links[0])
    email = _first(author, "email", "businessEmail", "publicEmail", "business_email", "public_email")
    email = str(email).strip().lower() if email else email_in(bio)
    if email:
        out["email"] = email

    profile_url = _first(author, "profileUrl", "channelUrl", "linkedinUrl", "pageUrl",
                         "facebookUrl", "twitterUrl")
    if not profile_url and author is not item:
        profile_url = _first(author, "url")
    if not profile_url and any(k in item for k in ("username", "biography", "pageName")):
        profile_url = _first(item, "url", "inputUrl")
    if profile_url:
        out["profile_url"] = profile_url

    category = _first(author, "businessCategoryName", "category")
    if not category and isinstance(author.get("categories"), list) and author["categories"]:
        category = author["categories"][0]
    if category:
        out["category"] = str(category)
    business = _first(author, "isBusinessAccount", "is_business_account")
    professional = author.get("professional") if isinstance(author.get("professional"), dict) else {}
    if business is None and professional.get("professional_type"):
        business = str(professional["professional_type"]).lower() == "business"
    if not category and isinstance(professional.get("category"), list) and professional["category"]:
        first_cat = professional["category"][0]
        category = first_cat.get("name") if isinstance(first_cat, dict) else str(first_cat)
        if category:
            out["category"] = str(category)
    commerce = author.get("commerceUserInfo") if isinstance(author.get("commerceUserInfo"), dict) else {}
    if business is None and commerce:
        business = commerce.get("commerceUser")
    if business is None and author.get("ttSeller") is not None:
        business = bool(author.get("ttSeller"))
    if business is not None:
        out["is_business"] = bool(business)
    location = _first(author, "channelLocation", "location", "address")
    if isinstance(location, str) and location.strip():
        out["location"] = location.strip()
    return out


def run_actor(token: str, actor: str, actor_input: dict, cap_usd: float | None,
              timeout_s: int = SYNC_TIMEOUT_S) -> RawProviderResponse:
    """Start one actor run, wait for it, read its dataset and its charges.
    200 carries {"items", "run"} (a run stopped by its charge cap or timeout
    still delivered what it returned); 408 a run that never finished; the
    HTTP status of a refused start; 502 a failed run. Shared with adapters
    that run an actor beside their own upstream (fireround)."""
    started = time.monotonic()
    params = {"token": token, "timeout": timeout_s, "waitForFinish": min(APIFY_WAIT_S, timeout_s)}
    if cap_usd:
        params["maxTotalChargeUsd"] = f"{cap_usd:.6f}"
    ms = lambda: int((time.monotonic() - started) * 1000)
    try:
        r = httpx.post(f"{APIFY_BASE}/acts/{actor}/runs", params=params, json=actor_input,
                       timeout=APIFY_WAIT_S + 30)
        body = parse_json(r)
        if r.status_code >= 400:
            message = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else body.get("error")
            return RawProviderResponse(r.status_code, {"error": message or f"apify HTTP {r.status_code}"}, ms())
        run = body.get("data") or {}
        deadline = started + timeout_s + 15
        while run.get("status") in ("READY", "RUNNING") and time.monotonic() < deadline:
            rr = httpx.get(f"{APIFY_BASE}/actor-runs/{run['id']}",
                           params={"token": token, "waitForFinish": APIFY_WAIT_S}, timeout=APIFY_WAIT_S + 30)
            run = parse_json(rr).get("data") or run
        if run.get("status") in ("READY", "RUNNING"):
            httpx.post(f"{APIFY_BASE}/actor-runs/{run['id']}/abort", params={"token": token}, timeout=30)
        items: list = []
        if run.get("defaultDatasetId"):
            ri = httpx.get(f"{APIFY_BASE}/datasets/{run['defaultDatasetId']}/items",
                           params={"token": token, "format": "json"}, timeout=60)
            data = ri.json() if ri.content else []
            items = data if isinstance(data, list) else []
        if run.get("id"):
            run = parse_json(httpx.get(f"{APIFY_BASE}/actor-runs/{run['id']}",
                                       params={"token": token}, timeout=30)).get("data") or run
    except httpx.TimeoutException:
        return RawProviderResponse(408, {"error": "actor run timed out"}, ms())
    keep = {k: run.get(k) for k in ("id", "status", "statusMessage", "usageTotalUsd", "chargedEventCounts")}
    status = str(run.get("status") or "")
    if items or status == "SUCCEEDED":
        return RawProviderResponse(200, {"items": items, "run": keep}, ms())
    if status in ("TIMED-OUT", "ABORTED", "READY", "RUNNING"):
        return RawProviderResponse(408, {"error": "actor run timed out", "run": keep}, ms())
    return RawProviderResponse(502, {"error": f"apify run {status.lower() or 'failed'}: {run.get('statusMessage') or ''}".strip(": "),
                                     "run": keep}, ms())


class ApifyAdapter:
    provider_slug = "apify"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ACTORS.keys())

    def validate_input(self, capability: str, payload: dict) -> dict:
        if capability == "social.search" and payload.get("platform") == "reddit" and payload.get("timeframe", "all") not in ("hour", "day", "week", "month", "year", "all"):
            raise err("invalid_request", "Reddit timeframe must be hour, day, week, month, year or all.")
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request",
                      f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability in ("social.comments", "social.post", "social.transcript") and not payload.get("platform"):
            inferred = _platform_from_url(payload.get("url", ""))
            if inferred:
                payload = {**payload, "platform": inferred}
        if (capability in ("social.comments", "social.post") and str(payload.get("platform") or "").lower() in ("x", "twitter")
                and not _tweet_id(payload.get("url"))):
            raise err("invalid_request", "An X post is named by its status URL (https://x.com/<handle>/status/<id>).")
        if capability in MAX_LIMITS and not 1 <= _limit(capability, payload) <= MAX_LIMITS[capability]:
            raise err("invalid_request", f"{capability} takes a limit from 1 to {MAX_LIMITS[capability]}.")
        if capability == "social.followers" and str(payload.get("direction") or "followers").lower() not in ("followers", "following"):
            raise err("invalid_request", "direction is followers (who follows the account) or following (who it follows).")
        if capability in ("social.followers", "social.contact") and not _bare_handle(payload.get("handle")):
            raise err("invalid_request", "handle is the account's @name or its profile URL.")
        if capability == "local.place":
            place = str(payload.get("place") or "").strip()
            if (_review_platform(place) != "google_maps" if place.startswith("http")
                    else (" " in place or len(place) < 10)):
                raise err("invalid_request", "local.place takes a Google Maps URL or a place ID (ChIJ...); "
                                             "find places by name or category with local.places.")
        if capability == "reviews.search" and not payload.get("platform"):
            inferred = _review_platform(payload.get("place", ""))
            if inferred:
                payload = {**payload, "platform": inferred}
            else:
                raise err("provider_not_available",
                          "apify reviews.search takes a Google Maps URL or place ID, or a Yelp "
                          "business URL; other review sites are not wired yet.")
        if capability == "person.enrich":
            url = str(payload.get("profile_url") or "").strip()
            if not url and str(payload.get("email") or "").strip():
                raise err("provider_not_available",
                          "apify person.enrich reads a public LinkedIn profile URL (https://www.linkedin.com/in/<name>), "
                          "not an email; only apollo enriches from an email.",
                          {"required": ["profile_url"]})
            if "linkedin.com/in/" not in url.lower():
                raise err("invalid_request",
                          "person.enrich needs profile_url, a public LinkedIn profile URL "
                          "(https://www.linkedin.com/in/<name>), or a work email.", {"required": ["profile_url"]})
        if capability == "people.search":
            apify_people.targets(payload)
        if capability == "people.search" and payload.get("person_ids"):
            raise err("provider_not_available", "person_ids come from a database preview and are revealed there.")
        if capability == "company.search" and not str(payload.get("query") or "").strip():
            raise err("invalid_request", "Missing required input field(s): query.",
                      {"required": ["query"]})
        if capability == "ads.search" and str(payload.get("platform", "")).lower() == "google":
            q = str(payload.get("query") or "").strip()
            if not (q.startswith("https://adstransparency.google.com/") or _looks_like_domain(q)):
                raise err("invalid_request",
                          "Google ads are looked up by advertiser domain (e.g. hubspot.com) or an "
                          "Ads Transparency Center URL; keyword search is Meta only.")
        if capability in ACTORS and _platform_key(capability, payload) is None:
            wired = ", ".join(sorted(k for k in ACTORS[capability] if k != "*" and k not in ALIASES))
            raise err("provider_not_available",
                      f"apify is not wired for platform '{payload.get('platform')}' on "
                      f"{capability} yet (available: {wired or 'default'}).")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        """The actor this request will run, at its rate card x the markup."""
        key = _platform_key(capability, payload)
        n = _limit(capability, payload) if capability in _PER_RESULT_CAPS else 1
        if capability == "people.search":
            short = str(payload.get("detail") or "full").lower() == "short"
            pages = -(-n // 25)
            return Quote(price_micro=pages * PEOPLE_PAGE_PRICE
                         + (PEOPLE_SHORT_PER_RESULT if short else PEOPLE_FULL_PER_RESULT) * n
                         + per_result(apify_people.resolution_budget(payload)))
        rate = _rate(capability, actor_id(capability, key, payload), payload) if key is not None else None
        if rate is not None:
            return Quote(price_micro=price(rate["base"] + rate["per_result"] * n))
        cap_pricing = PRICING.get(capability, {})
        pricing = cap_pricing.get(key or "") or cap_pricing.get("*")
        if pricing:
            return Quote(price_micro=pricing["base"] + pricing["per_result"] * n)
        return Quote(price_micro=self.price_micro)

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        token = get_settings().apify_api_token
        key = _platform_key(capability, payload)
        actor, build = actor_id(capability, key, payload), ACTORS[capability][key][1]
        if capability == "people.search":
            return apify_people.execute(payload, token, build, SYNC_TIMEOUT_S)
        resp = run_actor(token, actor, build(payload), charge_cap_usd(actor, capability, payload),
                         TIMEOUT_S_BY_CAPABILITY.get(capability, SYNC_TIMEOUT_S))
        if capability == "social.search" and key == "reddit" and \
                not (resp.status_code == 200 and _post_items(resp.payload.get("items") or [])) and \
                resp.status_code in (200, 408, 502):
            limit = int(payload.get("limit") or DEFAULT_LIMIT)
            again = run_actor(token, REDDIT_SEARCH_FALLBACK, _reddit_search_fallback_input(payload),
                              charge_cap_usd(REDDIT_SEARCH_FALLBACK, capability, payload),
                              REDDIT_SEARCH_FALLBACK_TIMEOUT_S)
            if again.status_code == 200:
                again.payload["items"] = _reddit_search_fallback_items(again.payload.get("items"))[:limit]
                again.payload["fallback_actor"] = REDDIT_SEARCH_FALLBACK
                resp = RawProviderResponse(200, again.payload, again.duration_ms + resp.duration_ms)
        if resp.status_code == 200:
            items = resp.payload["items"]
            resp.payload["items"] = _postprocess(capability, payload, items)
            if capability == "company.jobs":
                resp.payload["raw_items"] = len(items)
        return resp

    @staticmethod
    def _delivered(capability: str, response: RawProviderResponse) -> int:
        """Results this call delivered, counted the way the capability bills them."""
        items = response.payload.get("items", []) if isinstance(response.payload, dict) else []
        if not isinstance(items, list):
            return 0
        if capability == "social.comments":
            return len(_comment_rows(items))
        if capability in ("social.posts", "social.search"):
            return len(_post_items(items))
        if capability == "social.transcript":
            return sum(1 for it in items if isinstance(it, dict) and it.get("text"))
        if capability == "social.contact":
            return sum(1 for it in items if isinstance(it, dict) and (it.get("emails") or it.get("phones")))
        return len(items)

    def _card_usd(self, capability: str, key: str, payload: dict, response: RawProviderResponse) -> float | None:
        """The rate card for what this call delivered, in USD: per result on a
        list, and on the calls whose upstream price moves with the answer, the
        speech-to-text minutes (Instagram reels) or the addresses found (YouTube)."""
        rate = _rate(capability, actor_id(capability, key, payload), payload)
        if rate is None:
            return None
        n = self._delivered(capability, response)
        items = response.payload.get("items", []) if isinstance(response.payload, dict) else []
        rows = [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
        if capability == "social.transcript" and key == "instagram":
            minutes = sum(int(it.get("_audio_minutes") or 0) for it in rows)
            return IG_TRANSCRIPT_RESULT_USD * n + IG_AUDIO_MINUTE_USD * minutes
        if capability == "social.contact" and key == "youtube":
            return 0.0 + YOUTUBE_EMAIL_FOUND_USD * sum(len(it.get("emails") or []) for it in rows)
        if capability == "social.contact" and key == "instagram":
            return rate["base"] if n else 0.0
        return rate["base"] + rate["per_result"] * n

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """A per-result capability pays for the results it got, not the limit it
        asked; a transcript or a contact lookup pays for what it took upstream."""
        if capability == "people.search" or capability not in _PER_RESULT_CAPS | _DELIVERED_PRICED_CAPS:
            return None
        key = _platform_key(capability, payload)
        card = self._card_usd(capability, key, payload, response) if key is not None else None
        return None if card is None else price(card)

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        """What Apify billed for the run. Its pay-per-event charges land seconds
        after the run ends, so a run's figure is provisional here: the larger of
        the usageTotalUsd read so far and the rate card for the items delivered.
        app.apify_costs settles it on the final bill minutes later.
        people.search keeps its own page sum."""
        key = _platform_key(capability, payload)
        if key is None:
            return None, None
        run = response.payload.get("run") if isinstance(response.payload, dict) else None
        usage = (run or {}).get("usageTotalUsd")
        rate = _rate(capability, actor_id(capability, key, payload), payload)
        if capability != "people.search":
            if response.status_code in (400, 401, 402, 403, 404, 429) and not run:
                return 0, "estimated"
            reported = round(float(usage) * 1_000_000) if usage is not None else None
            card_usd = self._card_usd(capability, key, payload, response) if rate is not None else None
            if capability == "company.jobs" and rate is not None and "raw_items" in (response.payload or {}):
                card_usd = rate["base"] + rate["per_result"] * response.payload["raw_items"]
            card = round(card_usd * 1_000_000) if card_usd is not None else None
            if (run or {}).get("id") and (reported is not None or card is not None):
                return max(v for v in (reported, card) if v is not None), "provisional"
            if usage:
                return reported, "measured"
            return (card, "estimated") if card is not None else (None, None)
        if rate is None:
            return None, None
        n = response.payload.get("raw_items", self._delivered(capability, response))
        resolution = response.payload.get("resolution_cost_micro", 0)
        if "search_cost_micro" in response.payload:
            return resolution + response.payload["search_cost_micro"], "estimated"
        if response.payload.get("search_started") is False:
            return resolution, "estimated"
        pages = max(1, -(-n // 25)) if n else 1
        full = str(payload.get("detail") or "full").lower() != "short"
        return resolution + round((rate["base"] * pages + (0.0 * n if full else 0.0)) * 1_000_000), "estimated"

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        if response.status_code == 408:
            return Outcome("provider_timeout", billable=False, detail="apify actor timed out")
        if response.status_code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="apify rate limit")
        if response.status_code >= 400:
            detail = ""
            if isinstance(response.payload, dict):
                detail = str(response.payload.get("error", ""))[:400]
            return Outcome("provider_error", billable=False,
                           detail=detail or f"apify error {response.status_code}")
        items = response.payload.get("items", [])
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                           detail="actor returned no items")
        if not items:
            if capability == "company.jobs" and response.payload.get("raw_items"):
                no_match.detail = (f"LinkedIn returned {response.payload['raw_items']} postings, none with the query "
                                   "words in its title (a shorter title, or its variants joined with OR, widens the search)")
            if capability == "people.search" and response.payload.get("resolution_failed"):
                no_match.detail = "Could not resolve an unambiguous employer matching the requested company/domain."
            elif capability == "people.search" and response.payload.get("filtered_items"):
                no_match.detail = "No returned profile had a current position at the requested employer."
            return no_match
        if capability in ("seo.serp", "web.search") and not _collect_serp(items):
            return no_match
        if capability == "web.scrape" and len(_scrape_text(items).strip()) < MIN_SCRAPE_CHARS:
            return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                           detail=f"the page returned no readable content ({len(_scrape_text(items).strip())} characters): "
                                  "the site probably blocks crawlers or needs a login")
        if capability in ("social.posts", "social.search") and not _post_items(items):
            return no_match
        if capability == "social.comments" and not _comment_rows(items):
            return no_match
        if capability == "reviews.search" and not _review_rows(items):
            return no_match
        if capability == "person.enrich" and not _first(items[0], "firstName", "lastName", "linkedinUrl"):
            return no_match
        if capability == "social.post" and not _post_items(items):
            return no_match
        if capability == "social.profile" and not _profile_found(items[0]):
            no_match.detail = "no account with this handle (the actor returned an empty profile)"
            return no_match
        if capability == "social.transcript" and not self._delivered(capability, response):
            no_match.detail = str(items[0].get("_miss") or "the video has no transcript")
            return no_match
        if capability == "social.contact" and not self._delivered(capability, response):
            no_match.detail = ("no public email or phone: this YouTube channel keeps its business email behind "
                               "YouTube's sign-in wall" if items[0].get("hidden_email")
                               else "the profile shows no public email or phone")
            return no_match
        if capability == "local.place" and not _first(items[0], "title", "name", "placeId"):
            return no_match
        if capability in ("company.enrich", "company.search") and not _first(items[0], "name", "linkedinUrl"):
            return no_match
        return Outcome("succeeded", billable=True)

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        items = response.payload.get("items", [])
        if capability == "people.search":
            people = [_person_row(it) for it in items if isinstance(it, dict)]
            return {"people": people, "provider_items": len(people),
                    "quality": {"raw_profiles": response.payload.get("raw_items", len(people)),
                                "excluded_profiles": response.payload.get("filtered_items", 0),
                                "employer_identity_checked": bool(response.payload.get("resolved_employers"))}}
        if capability == "company.jobs":
            jobs = [_job_row(it) for it in items if isinstance(it, dict)]
            out = {"jobs": jobs, "provider_items": len(jobs)}
            if "raw_items" in response.payload:
                out["quality"] = {"raw_postings": response.payload["raw_items"],
                                  "excluded_postings": response.payload["raw_items"] - len(jobs)}
            return out
        if capability in ("social.posts", "social.search"):
            posts = [_post_row(it) for it in _post_items(items)]
            return {"posts": posts, "provider_items": len(posts)}
        if capability == "social.comments":
            rows = [_comment_row(it) for it in _comment_rows(items)]
            return {"comments": rows, "provider_items": len(rows)}
        if capability == "reviews.search":
            reviews = [_review_row(it) for it in _review_rows(items)]
            return {"place": _review_place(items), "reviews": reviews, "provider_items": len(reviews)}
        if capability == "local.places":
            places = [_place_row(it, i) for i, it in enumerate(items) if isinstance(it, dict)]
            first = items[0] if items and isinstance(items[0], dict) else {}
            return {"query": _first(first, "searchString") or "", "places": places,
                    "provider_items": len(places)}
        if capability == "person.enrich":
            return _person(items[0] if items else {})
        if capability == "company.enrich":
            row = _company_row(items[0] if items else {})
            hq = row.pop("headquarters")
            return {"company": {"name": row["name"], "domain": row["domain"], "description": row["description"],
                                "profile_url": row["linkedin_url"], "website": row["website"],
                                "tagline": row["tagline"], "type": row["type"],
                                "universal_name": row["universal_name"]},
                    "industry": row["industry"], "employee_range": row["employee_range"],
                    "employee_count": row["employee_count"], "founded": row["founded"],
                    "location": hq, "revenue": "", "funding": "", "followers": row["followers"],
                    "specialties": row["specialties"], "competitors": []}
        if capability == "company.search":
            rows = [_company_row(it) for it in items if isinstance(it, dict)]
            for row in rows:
                row.pop("headquarters")
            return {"companies": rows, "provider_items": len(rows)}
        if capability == "social.profile":
            return {"profile": _profile(items[0] if items else {})}
        if capability == "social.post":
            it = items[0] if items else {}
            return {"platform": it.get("_platform") or "", "post": _post_row(it)}
        if capability in ("social.profile_search", "social.followers"):
            rows = [_profile_row(it) for it in items if isinstance(it, dict)]
            return {"profiles": rows, "provider_items": len(rows)}
        if capability == "social.transcript":
            t = {k: v for k, v in (items[0] if items else {}).items() if not k.startswith("_")}
            return {"platform": (items[0] if items else {}).get("_platform") or "", **t}
        if capability == "social.contact":
            c = {k: v for k, v in (items[0] if items else {}).items() if not k.startswith("_")}
            return {"platform": (items[0] if items else {}).get("_platform") or "", "contact": c}
        if capability == "local.place":
            it = items[0] if items else {}
            out = {"place": _place_detail(it)}
            if any(k in it for k in MAPS_CONTACT_FIELDS):
                out["contacts"] = _maps_contacts(it)
            return out
        if capability == "ads.search":
            ads = [_ad_row(it) for it in items]
            out = {"ads": ads, "provider_items": len(items)}
            if items and items[0].get("_match"):
                out["match"] = items[0]["_match"]
            return out
        if capability in ("seo.serp", "web.search"):
            results = _collect_serp(items)
            return {"results": results, "provider_items": len(results)}
        if capability == "web.scrape":
            it = items[0] if items else {}
            meta = it.get("metadata") or {}
            return {"url": _first(it, "url") or "",
                    "title": _first(meta, "title") or _first(it, "title") or "",
                    "markdown": _scrape_text(items)}
        return {"items": items}


def _postprocess(capability: str, payload: dict, items: list) -> list:
    """Request-aware trimming that classify()/normalize() cannot do alone."""
    if capability == "company.enrich":
        if "linkedin.com/company/" in str(payload.get("linkedin_url") or ""):
            return items
        want = _registrable(_host(payload["domain"]))
        return [it for it in items if isinstance(it, dict) and it.get("website")
                and _registrable(_host(it["website"])) == want]
    if capability == "company.jobs":
        return _titled_jobs(payload, items)
    platform = str(payload.get("platform") or "").lower()
    platform = "x" if platform == "twitter" else platform
    rows = [it for it in items if isinstance(it, dict)]
    if capability == "social.comments" and platform == "x":
        root = _tweet_id(payload.get("url"))
        return [it for it in rows if str(it.get("id")) != root][:int(payload.get("limit") or DEFAULT_LIMIT)]
    if capability == "social.post":
        post = _one_post(platform, payload, rows)
        return [{**post, "_platform": platform}] if post else []
    if capability == "social.profile_search":
        found = _searched_profiles(platform, rows)
        return [{**it, "_platform": platform} for it in found][:_limit(capability, payload)]
    if capability == "social.followers":
        found = _connected_profiles(platform, payload, rows)
        return [{**it, "_platform": platform} for it in found][:_limit(capability, payload)]
    if capability == "social.transcript":
        t = _transcript(platform, payload, rows)
        return [{**t, "_platform": platform}] if t else []
    if capability == "social.contact":
        c = _contact(platform, rows)
        return [{**c, "_platform": platform}] if c else []
    if capability == "ads.search" and platform in ("", "meta", "facebook"):
        return _meta_advertiser_ads(payload, rows)
    return items


_DISPLAY_URL_RE = re.compile(r"^(?:\S{1,2}\s+)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+/\S*\s+", re.I)


def _ocr_copy(text):
    """Google's OCR'd text ads open with the display URL, sometimes after a
    stray glyph from the favicon ("w www.invisibletech.ai/ We've Trained...")."""
    return _DISPLAY_URL_RE.sub("", text, count=1) if isinstance(text, str) else text


def _templated(text) -> bool:
    """Catalog ads ship placeholders ("{{product.name}}") instead of copy."""
    return isinstance(text, str) and "{{" in text


def _ad_row(it: dict) -> dict:
    """One ad from either actor: Meta (snapshot, cards, epoch startDate) or
    Google (advertiserName, variations, firstShown)."""
    snapshot = it.get("snapshot") if isinstance(it.get("snapshot"), dict) else {}
    body = snapshot.get("body")
    body = body.get("text") if isinstance(body, dict) else body
    card = next((c for c in snapshot.get("cards") or [] if isinstance(c, dict)), {})
    variations = [v for v in it.get("variations") or [] if isinstance(v, dict)]
    variation = next((v for v in variations if _first(v, "headline", "description", "body")),
                     variations[0] if variations else {})
    headline = next((h for h in (_first(snapshot, "title"), _first(card, "title"), _first(snapshot, "linkDescription"),
                                 _first(variation, "headline", "title"), _first(it, "title", "headline"))
                     if h and not _templated(h)), "")
    text = next((t for t in (body, _first(card, "body"), _ocr_copy(_first(variation, "description", "body", "text")),
                             _first(it, "adText", "text", "description"))
                 if t and not _templated(t)), "")
    archive_id = _first(it, "adArchiveID", "adArchiveId")
    url = _first(it, "url", "adLibraryUrl", "snapshotUrl") or (
        f"https://www.facebook.com/ads/library/?id={archive_id}" if archive_id else "")
    image = next((i for i in snapshot.get("images") or [] if isinstance(i, dict)), {})
    video = next((v for v in snapshot.get("videos") or [] if isinstance(v, dict)), {})
    preview = (_first(it, "previewUrl") or _first(image, "originalImageUrl", "resizedImageUrl")
               or _first(video, "videoPreviewImageUrl") or _first(card, "originalImageUrl", "videoPreviewImageUrl")
               or _first(variation, "imageUrl") or "")
    return {
        "advertiser": _first(it, "pageName", "advertiser", "advertiserName") or _first(snapshot, "pageName") or "",
        "headline": html.unescape(str(headline)),
        "text": html.unescape(str(text))[:2000],
        "url": url,
        "started_at": _iso(_first(it, "startDateFormatted", "startDate", "firstShown", "creationTime")),
        "format": _first(it, "format") or _first(snapshot, "displayFormat") or "",
        "preview_url": preview,
    }


def _one_post(platform: str, payload: dict, rows: list[dict]) -> dict | None:
    """The one post a URL names, in the flat shape _post_row reads."""
    if platform == "reddit":
        for it in rows:
            if it.get("_type", "post") == "post" and it.get("_status", "found") == "found" and it.get("title"):
                out = dict(it)
                link = str(it.get("permalink") or "")
                if link:
                    out["url"] = link if link.startswith("http") else "https://www.reddit.com" + link
                if it.get("selftext"):
                    out["body"] = it["selftext"]
                return out
        return None
    if platform == "linkedin":
        return next((_flat_linkedin_post(it) for it in rows if isinstance(it.get("post"), dict) or it.get("text")), None)
    posts = _post_items(rows)
    if platform == "x":
        want = _tweet_id(payload.get("url"))
        return next((p for p in posts if str(p.get("id")) == want), posts[0] if posts else None)
    if platform == "instagram":
        posts = [p for p in posts if p.get("shortCode")]
        want = _instagram_code(payload.get("url"))
        return next((p for p in posts if p["shortCode"] == want), posts[0] if posts else None)
    return posts[0] if posts else None


_IG_CODE = re.compile(r"instagram\.com/(?:[^/?#]+/)?(?:p|reels?|tv)/([A-Za-z0-9_-]+)")


def _instagram_code(url) -> str:
    """The shortCode an Instagram post, reel or IGTV URL names ("" if none)."""
    m = _IG_CODE.search(str(url or ""))
    return m.group(1) if m else ""


def _flat_linkedin_post(it: dict) -> dict:
    """apimaestro nests the post: {post, author, media, stats}."""
    post = it.get("post") if isinstance(it.get("post"), dict) else None
    if post is None:
        return it
    author = it.get("author") if isinstance(it.get("author"), dict) else {}
    stats = it.get("stats") if isinstance(it.get("stats"), dict) else {}
    return {"id": post.get("id"), "url": post.get("url"), "text": post.get("text"),
            "postedAt": post.get("created_at"), "type": post.get("type"),
            "author": {"name": author.get("name"), "headline": author.get("headline"),
                       "profileUrl": author.get("profile_url"), "profilePicture": author.get("profile_picture")},
            "likeCount": stats.get("total_reactions"), "commentCount": stats.get("comments"),
            "shareCount": stats.get("shares")}


_ACCOUNT_KEYS = {"x": ("userName",), "instagram": ("username",), "tiktok": ("uniqueId", "name"),
                 "youtube": ("channelUrl", "channelUsername")}


def _is_account(platform: str, it: dict) -> bool:
    if it.get("error") or it.get("noResults") or it.get("type") not in (None, "user", "FOLLOWER", "FOLLOWING"):
        return False
    return bool(_first(it, *_ACCOUNT_KEYS.get(platform, ("username",))))


def _searched_profiles(platform: str, rows: list[dict]) -> list[dict]:
    if platform == "youtube":
        rows = [_flat_youtube_channel(it) for it in rows]
    return [it for it in rows if _is_account(platform, it)]


def _flat_youtube_channel(it: dict) -> dict:
    """maximedupre nests the channel: {channel, metrics, profile, images}."""
    ch = it.get("channel") if isinstance(it.get("channel"), dict) else None
    if ch is None:
        return it
    metrics = it.get("metrics") if isinstance(it.get("metrics"), dict) else {}
    prof = it.get("profile") if isinstance(it.get("profile"), dict) else {}
    images = it.get("images") if isinstance(it.get("images"), dict) else {}
    description = ch.get("description") if ch.get("description") != "..." else ""
    links = prof.get("externalLinks") if isinstance(prof.get("externalLinks"), list) else []
    return {"name": ch.get("title"), "channelUsername": str(ch.get("handle") or "").lstrip("@"),
            "channelUrl": ch.get("url"), "description": description or "", "followers": metrics.get("subscribers"),
            "videos": metrics.get("videos"), "verified": ch.get("isVerified"), "avatarUrl": images.get("avatarUrl"),
            "links": links, "location": prof.get("country")}


def _connected_profiles(platform: str, payload: dict, rows: list[dict]) -> list[dict]:
    """Followers or followed accounts only: never the requested account itself,
    never a row of the other direction."""
    want = _bare_handle(payload.get("handle")).lower()
    following = _following(payload)
    out = []
    for it in rows:
        if it.get("error"):
            continue
        if platform == "tiktok":
            a = it.get("authorMeta") if isinstance(it.get("authorMeta"), dict) else {}
            c = it.get("connectedTo") if isinstance(it.get("connectedTo"), dict) else {}
            kind = str(it.get("connectionType") or "").lower()
            if kind and kind.startswith("following") != following:
                continue
            it = c if str(a.get("name") or "").lower() == want else a
        if platform == "instagram" and str(it.get("type") or "").upper() not in ("", "FOLLOWING" if following else "FOLLOWER"):
            continue
        if not _is_account(platform, it) or str(_first(it, "userName", "username", "uniqueId", "name") or "").lower() == want:
            continue
        out.append(it)
    return out


PROFILE_URLS = {"x": "https://x.com/{}", "instagram": "https://www.instagram.com/{}/",
                "tiktok": "https://www.tiktok.com/@{}", "youtube": "https://www.youtube.com/@{}"}


def _verified(author: dict):
    """True when any of the actor's flags says so. X ships the legacy
    isVerified (false for nearly everyone now) next to isBlueVerified, so
    reading the first flag alone marked Elad Gil and dharmesh unverified."""
    flags = [author[k] for k in ("isBlueVerified", "isVerified", "verified") if author.get(k) is not None]
    return True if True in flags else (flags[0] if flags else None)


def _profile(it: dict, tiktok: bool | None = None) -> dict:
    """One account in the social.profile shape, from any wired actor's row."""
    author = it.get("author") or it.get("authorMeta") or it
    if isinstance(it.get("repostedBy"), dict):
        author = it["repostedBy"]
    if ("authorMeta" in it) if tiktok is None else tiktok:
        name = _first(author, "nickName", "name") or ""
        handle = _first(author, "uniqueId", "name") or ""
    else:
        name = _first(author, "name", "fullName", "nickName", "channelName", "title") or ""
        handle = _first(author, "userName", "username", "uniqueId",
                        "publicIdentifier", "channelUsername", "pageName") or ""
    bio = _expand_tco(_first(author, "description", "biography", "signature",
                             "headline", "channelDescription", "intro") or "", author)
    profile = {
        "name": name,
        "handle": handle,
        "followers": _first(author, "followers", "followersCount", "fans",
                            "followerCount", "numberOfSubscribers"),
        "bio": bio,
        "verified": _verified(author),
    }
    profile["avatar_url"] = avatar_url(author) or avatar_url(it)
    profile.update(_profile_contact(author, it, bio, (handle, name)))
    return profile


def _profile_found(it) -> bool:
    """Whether the row social.profile reads names an account. X's actor answers a
    handle that does not exist (or has never posted) with one row of empty
    fields; Instagram's and Facebook's answer a missing page with a row carrying
    `error`. Both used to normalize to an empty profile and bill as a match
    (2026-12-05: five guessed X handles charged). No handle, no name and no
    followers is a miss, and on a per_match capability a miss is free."""
    if not isinstance(it, dict) or it.get("error") or it.get("errorDescription"):
        return False
    prof = _profile(it)
    return bool(prof["handle"] or prof["name"]) or prof["followers"] is not None


def _profile_row(it: dict) -> dict:
    """A profile in a list (search results, followers): the social.profile
    shape plus the platform, a profile URL and the private flag."""
    platform = str(it.get("_platform") or "")
    row = {"platform": platform, **_profile(it, tiktok=platform == "tiktok")}
    if not row.get("profile_url") and row["handle"] and platform in PROFILE_URLS:
        row["profile_url"] = PROFILE_URLS[platform].format(str(row["handle"]).lstrip("@"))
    private = _first(it, "isPrivate", "private", "privateAccount", "protected")
    if private is not None:
        row["private"] = bool(private)
    return row


TRANSCRIPT_MAX_CHARS, TRANSCRIPT_MAX_SEGMENTS = 100_000, 3_000
_CUE_TAG = re.compile(r"<[^>]+>")


def _cue_seconds(stamp: str) -> float | None:
    """00:00:04,960 (SRT), 00:00:0,320 (the YouTube actor), 00:04.960 (short WebVTT)."""
    parts = stamp.strip().split(" ")[0].replace(",", ".").split(":")
    try:
        nums = [float(x) for x in parts]
    except ValueError:
        return None
    seconds = 0.0
    for n in nums:
        seconds = seconds * 60 + n
    return round(seconds, 3)


def _parse_cues(raw: str) -> tuple[str, list[dict]]:
    """Plain text and timed segments from SRT or WebVTT. Auto captions repeat
    each line across rolling cues and pad with empty ones: both are dropped."""
    if "-->" not in raw:
        return raw.strip()[:TRANSCRIPT_MAX_CHARS], []
    segments: list[dict] = []
    for block in re.split(r"\n\s*\n", raw.replace("\r", "")):
        lines = [ln for ln in block.split("\n") if ln.strip()]
        at = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if at is None:
            continue
        start, end = (_cue_seconds(x) for x in lines[at].split("-->", 1))
        text = " ".join(_CUE_TAG.sub("", ln).strip() for ln in lines[at + 1:]).strip()
        if not text or (segments and text == segments[-1]["text"]):
            continue
        segments.append({"start": start, "end": end, "text": text})
    text = " ".join(s["text"] for s in segments)
    return text[:TRANSCRIPT_MAX_CHARS], segments[:TRANSCRIPT_MAX_SEGMENTS]


def _transcript(platform: str, payload: dict, rows: list[dict]) -> dict | None:
    """The spoken text of one video, or a miss that says why."""
    it = next((r for r in rows if not r.get("error")), rows[0] if rows else None)
    if it is None:
        return None
    url = _first(it, "url", "webVideoUrl", "inputUrl") or str(payload.get("url") or "")
    if platform == "youtube":
        want = str(payload.get("language") or "").lower()
        subs = [s for s in it.get("subtitles") or [] if isinstance(s, dict)]
        subs.sort(key=lambda s: (bool(want) and want != "any" and str(s.get("language") or "").lower() != want,
                                 str(s.get("type") or "") == "auto_generated"))
        for s in subs:
            text, segments = _parse_cues(str(_first(s, "srt", "vtt", "plaintext", "xml", "text") or ""))
            if text:
                return {"url": url, "title": it.get("title") or "", "language": s.get("language") or "",
                        "captions": s.get("type") or "", "source": "captions", "text": text, "segments": segments}
        return {"url": url, "text": "", "_miss": "the video has no captions" + (f" in '{want}'" if want and want != "any" else "")}
    if platform == "tiktok":
        text, segments = _parse_cues(str(_first(it, "transcript", "subtitles") or ""))
        if not text:
            return {"url": url, "text": "", "_miss": "the video has no captions to read (TikTok returns a transcript only when it has one)"}
        return {"url": url, "language": it.get("language") or "", "source": "captions", "text": text, "segments": segments}
    if platform == "instagram":
        text = str(it.get("transcript") or "").strip()
        if it.get("error") or str(it.get("transcriptionStatus") or "succeeded") != "succeeded" or not text:
            reason = it.get("errorMessage") or it.get("error") or "no transcript for this reel"
            return {"url": url, "text": "", "_miss": str(reason)[:300]}
        minutes = int(it.get("audioMinutesCharged") or 0)
        segments = [{"start": s.get("start"), "end": s.get("end"), "text": s.get("text")}
                    for s in it.get("segments") or [] if isinstance(s, dict) and s.get("text")]
        return {"url": url, "language": it.get("language") or "", "duration": it.get("durationSeconds"),
                "source": "speech_to_text" if minutes else "captions", "text": text[:TRANSCRIPT_MAX_CHARS],
                "segments": segments[:TRANSCRIPT_MAX_SEGMENTS], "_audio_minutes": minutes}
    return None


_EMAIL_SHAPE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)


def _clean_contact(c: dict) -> dict:
    """Deduped, well-formed emails and phones; empty fields dropped."""
    emails: list[str] = []
    for e in c.pop("emails", None) or []:
        e = str(e or "").strip().lower().removeprefix("mailto:")
        if _EMAIL_SHAPE.match(e) and e not in emails:
            emails.append(e)
    phones: list[str] = []
    for p in c.pop("phones", None) or []:
        p = str(p or "").strip()
        if p and p not in phones:
            phones.append(p)
    out = {k: v for k, v in c.items() if v not in (None, "", [], {})}
    if emails:
        out["email"], out["emails"] = emails[0], emails
    if phones:
        out["phone"], out["phones"] = phones[0], phones
    return out


_YOUTUBE_SOCIALS = (("instagram", "instagramUrl"), ("x", "xUrl"), ("linkedin", "linkedinUrl"),
                    ("facebook", "facebookUrl"), ("tiktok", "tiktokUrl"))


def _contact(platform: str, rows: list[dict]) -> dict | None:
    """Public contact details behind one profile, in one shape across platforms."""
    it = next((r for r in rows if not r.get("error")), None)
    if it is None:
        return None
    if platform == "instagram":
        return _clean_contact({"name": it.get("full_name"), "handle": it.get("username"),
                               "profile_url": it.get("profile_url"), "emails": [it.get("email")],
                               "phones": [it.get("phone")], "whatsapp": it.get("whatsapp"),
                               "website": it.get("external_url"), "category": it.get("category"),
                               "is_business": it.get("is_business"), "followers": it.get("followers")})
    if platform == "youtube":
        found = [e if isinstance(e, dict) else {"email": e} for e in it.get("emails") or []]
        sources = [{"email": str(_first(e, "email", "address", "value") or "").lower(), "source": e.get("source") or ""}
                   for e in found if _first(e, "email", "address", "value")]
        out = _clean_contact({"name": it.get("channelName"), "handle": str(it.get("channelHandle") or "").lstrip("@"),
                              "profile_url": it.get("channelUrl"),
                              "emails": [it.get("youtubeEmail")] + [s["email"] for s in sources],
                              "website": it.get("websiteUrl"),
                              "socials": {k: it[f] for k, f in _YOUTUBE_SOCIALS if it.get(f)},
                              "followers": it.get("subscriberCount")})
        if sources:
            out["sources"] = sources
        if it.get("hasHiddenEmail"):
            out["hidden_email"] = True
        return out
    if platform == "facebook":
        categories = it.get("categories") if isinstance(it.get("categories"), list) else []
        return _clean_contact({"name": _first(it, "title", "pageName"), "handle": it.get("pageName"),
                               "profile_url": _first(it, "pageUrl", "facebookUrl", "url"),
                               "emails": [it.get("email")], "phones": [it.get("phone")],
                               "website": it.get("website"), "address": it.get("address"),
                               "category": categories[0] if categories else None})
    return None


MAPS_CONTACT_FIELDS = ("emails", "phones", "facebooks", "instagrams", "linkedIns", "twitters",
                       "youtubes", "tiktoks", "pinterests")


def _place_detail(it: dict) -> dict:
    """One Google Maps place: the local.places row plus what a detail lookup adds."""
    row = _place_row(it, 0)
    row.pop("position", None)
    categories = it.get("categories") if isinstance(it.get("categories"), list) else []
    hours = [{"day": h.get("day"), "hours": h.get("hours")} for h in it.get("openingHours") or [] if isinstance(h, dict)]
    extra = {"categories": [str(c) for c in categories], "description": it.get("description"),
             "price": it.get("price"), "opening_hours": hours,
             "permanently_closed": it.get("permanentlyClosed"), "temporarily_closed": it.get("temporarilyClosed"),
             "city": it.get("city"), "postal_code": it.get("postalCode"), "country_code": it.get("countryCode"),
             "plus_code": it.get("plusCode"), "cid": it.get("cid"), "url": it.get("url"),
             "reviews_distribution": it.get("reviewsDistribution")}
    row.update({k: v for k, v in extra.items() if v not in (None, "", [], {})})
    return row


def _maps_contacts(it: dict) -> dict:
    """The website's contact details the Maps actor found (scrapeContacts)."""
    socials = {name: it[key] for name, key in (("facebook", "facebooks"), ("instagram", "instagrams"),
                                              ("linkedin", "linkedIns"), ("x", "twitters"), ("youtube", "youtubes"),
                                              ("tiktok", "tiktoks"), ("pinterest", "pinterests"))
               if isinstance(it.get(key), list) and it[key]}
    out = _clean_contact({"emails": it.get("emails") if isinstance(it.get("emails"), list) else [],
                          "phones": it.get("phones") if isinstance(it.get("phones"), list) else []})
    if socials:
        out["socials"] = socials
    return out


def _collect_serp(items: list) -> list[dict]:
    """Flatten google-search-scraper output (one item per results page)."""
    out = []
    for page in items:
        organic = page.get("organicResults")
        rows = organic if isinstance(organic, list) else ([page] if page.get("url") else [])
        for r in rows:
            url = _first(r, "url", "link") or ""
            out.append({
                "position": r.get("position", len(out) + 1),
                "title": _first(r, "title") or "",
                "url": url,
                "domain": _host(url) if url else "",
                "snippet": _first(r, "description", "snippet") or "",
            })
    return out


MIN_SCRAPE_CHARS = 40


def _scrape_text(items: list) -> str:
    it = items[0] if items and isinstance(items[0], dict) else {}
    return str(_first(it, "markdown", "text") or "")


def _post_items(items: list) -> list[dict]:
    """Post rows only. Reddit's actor adds community and user rows to a
    search; X's answers a miss with one row of empty fields; Instagram's
    answers a private, missing or blocked page with a row carrying `error`.
    None is a post, so none is returned or billed."""
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if (it.get("dataType") or it.get("type")) in ("community", "subreddit", "user"):
            continue
        if it.get("error") or it.get("errorDescription"):
            continue
        if not (_first(it, "url", "twitterUrl", "postUrl", "post_url", "webVideoUrl", "linkedinUrl")
                or _first(it, "text", "full_text", "content", "message", "caption", "title", "body")):
            continue
        out.append(it)
    return out


def _iso(value) -> str:
    """One timestamp shape across actors: ISO 8601 in UTC. Epoch seconds or
    milliseconds (LinkedIn), X's ctime string ("Sat Sep 12 21:02:15 +0000
    2026") and RFC 2822 dates convert; ISO strings pass through."""
    if value in (None, ""):
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        n = float(value)
        if n > 1e11:
            n /= 1000
        try:
            return datetime.fromtimestamp(n, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        except (OverflowError, OSError, ValueError):
            return str(value)
    text = str(value).strip()
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%a, %d %b %Y %H:%M:%S %z"):
        try:
            return datetime.strptime(text, fmt).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        except ValueError:
            continue
    return text


def _clean_text(value) -> str:
    """Actor text with HTML entities decoded (Reddit ships &amp;#39; and &amp;quot;)."""
    return html.unescape(str(value or ""))


def _count(*sources: tuple[dict, tuple[str, ...]]):
    """The first count among (dict, keys) sources, 0 included. An `or` chain
    skipped a real 0 and fell through to a sibling key: LinkedIn search rows
    carry engagement.comments 0 next to a comments list, so replies came
    back as [] (production, 2026-09-29)."""
    for d, keys in sources:
        for k in keys:
            v = d.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return v
            if isinstance(v, str) and v.strip():
                return v
    return None


def _post_row(it: dict) -> dict:
    """One normalized post from any wired posts/search actor output."""
    author = next((it[k] for k in ("author", "user", "authorMeta") if isinstance(it.get(k), dict)), {})
    engagement = it.get("engagement") if isinstance(it.get("engagement"), dict) else {}
    posted = it.get("postedAt")
    if isinstance(posted, dict):
        posted = _first(posted, "timestamp", "date")
    text = _clean_text(_first(it, "text", "full_text", "content", "message", "caption", "title") or "")
    row = {
        "id": str(_first(it, "id", "postId", "shortCode", "url") or ""),
        "url": _first(it, "url", "twitterUrl", "postUrl", "post_url", "webVideoUrl", "linkedinUrl") or "",
        "text": text[:2000],
        "created_at": _iso(posted or _first(it, "createdAt", "created_at", "timestamp",
                                            "createTimeISO", "time", "date", "created_utc")),
        "author": _first(author, "name", "userName", "username") or
                  _first(it, "username", "ownerUsername", "channelUsername", "channelName", "pageName") or (it.get("author") if isinstance(it.get("author"), str) else ""),
        "author_handle": _first(author, "userName", "username", "screen_name", "uniqueId",
                                "publicIdentifier", "universalName") or
                         _first(it, "username", "ownerUsername", "channelUsername", "uniqueId", "authorUsername") or (it.get("author") if isinstance(it.get("author"), str) else ""),
        "engagement": {
            "likes": _count((engagement, ("likes", "likeCount")),
                            (it, ("likeCount", "likes", "upVotes", "likesCount", "diggCount", "score"))),
            "replies": _count((engagement, ("comments", "commentCount")),
                              (it, ("replyCount", "comments", "numberOfComments",
                                    "commentsCount", "commentCount", "num_comments"))),
            "reposts": _count((engagement, ("shares", "reposts")),
                              (it, ("retweetCount", "reposts", "shareCount", "sharesCount", "shares"))),
            "views": _count((it, ("viewCount", "views", "playCount", "videoViewCount", "videoPlayCount", "viewsCount"))),
        },
    }
    avatar = _first(author, "profilePicture", "profileImageUrl", "profile_image_url_https", "profileImageUrlHttps", "profile_picture_url", "icon_img", "avatar", "avatarUrl") or _first(it, "authorAvatar", "author_avatar", "author_avatar_url", "profilePicture", "profile_picture_url")
    if isinstance(avatar, str) and avatar.startswith("https://"):
        row["author_avatar_url"] = avatar
    row["author_avatar_url"] = avatar_url(author) or avatar_url(it)
    row["is_video"] = bool(it.get("videoUrl") or it.get("videoMeta") or it.get("type") in ("Video", "video", "Reel") or it.get("isVideo"))
    author_url = _first(author, "profileUrl", "url", "twitterUrl", "linkedinUrl") or _first(it, "channelUrl", "ownerUrl", "authorUrl")
    if author_url and author_url != row["url"]:
        row["author_url"] = author_url
    reposter = it.get("repostedBy") if isinstance(it.get("repostedBy"), dict) else None
    if reposter:
        row["reposted_by"] = _first(reposter, "name") or ""
        row["reposted_by_handle"] = _first(reposter, "publicIdentifier", "universalName") or ""
    body = _clean_text(_first(it, "body", "description") or "")
    if body and body != text:
        row["body"] = body[:2000]
    community = _first(it, "communityName", "subreddit")
    if community:
        row["community"] = community
    return row


def _comment_rows(items: list) -> list[dict]:
    """Comment items only: Reddit's actor mixes the post in with its comments;
    X's replies actor types its rows "reply"."""
    rows = [it for it in items if isinstance(it, dict)]
    typed = [it for it in rows if it.get("dataType") or it.get("type")]
    if typed:
        return [it for it in typed if (it.get("dataType") or it.get("type")) in ("comment", "reply")]
    return rows


def _comment_row(it: dict) -> dict:
    actor = next((it[k] for k in ("actor", "author", "user") if isinstance(it.get(k), dict)), None)
    author = (_first(actor, "name", "username") if actor else None) or \
        _first(it, "author", "uniqueId", "ownerUsername", "username", "authorName") or ""
    engagement = it.get("engagement") if isinstance(it.get("engagement"), dict) else {}
    likes = _first(it, "voteCount", "diggCount", "likesCount", "upVotes", "upvotes", "likes", "likeCount")
    reactions = it.get("reactionTypeCounts")
    if likes is None and isinstance(reactions, list):
        likes = sum(int(r.get("count") or 0) for r in reactions if isinstance(r, dict))
    if likes is None:
        likes = _count((engagement, ("likes",)))
    author_url = (_first(actor, "profileUrl", "url", "linkedinUrl") if actor else None) or \
        _first(it, "authorUrl", "ownerUrl", "authorChannelUrl")
    handle = _first(actor, "userName", "screen_name") if actor else None
    headline = _first(actor, "position", "headline", "occupation") if actor else None
    replies = _first(it, "replyCount", "replyCommentTotal", "repliesCount", "numComments", "numberOfReplies")
    if replies is None:
        replies = _count((engagement, ("comments",)))
    return {
        "id": str(_first(it, "cid", "id", "commentId", "comment_id") or ""),
        "text": _clean_text(_first(it, "text", "comment", "commentary", "contentText", "body") or "")[:2000],
        "author": author if isinstance(author, str) else str(author),
        **({"author_handle": handle} if handle else {}),
        **({"author_url": author_url} if author_url else {}),
        **({"author_headline": str(headline)[:300]} if isinstance(headline, str) and headline.strip() else {}),
        "likes": likes,
        "replies": replies,
        "created_at": _iso(_first(it, "publishedTimeText", "createTimeISO", "timestamp", "createdAt",
                                  "created_time", "date")),
        "url": _first(it, "url", "pageUrl", "videoWebUrl", "postUrl", "linkedinUrl", "permalink") or "",
    }


def _review_rows(items: list) -> list[dict]:
    """One row per review, with the place's own fields repeated on each row."""
    return [it for it in items if isinstance(it, dict)]


def _review_row(it: dict) -> dict:
    user = it.get("user") if isinstance(it.get("user"), dict) else {}
    author = it.get("author")
    if isinstance(author, dict):
        author = _first(author, "name", "username")
    author = author or _first(user, "name", "username") or \
        _first(it, "reviewerName", "name", "authorName") or ""
    owner = _first(it, "responseFromOwnerText", "ownerResponse", "businessResponse") or ""
    if isinstance(owner, dict):
        owner = _first(owner, "text", "comment") or ""
    row = {
        "author": author,
        "text": str(_first(it, "text", "textTranslated", "comment", "content") or "")[:2000],
        "rating": _first(it, "stars", "rating"),
        "published_at": _first(it, "publishedAtDate", "publishedDate", "publishAt", "date",
                               "createdAt") or "",
        "url": _first(it, "reviewUrl", "url", "link") or "",
        "owner_response": str(owner)[:2000],
        "likes": _first(it, "likesCount", "helpfulVotes", "reactionHelpfulCount", "useful"),
    }
    if _first(it, "title") and not it.get("placeId"):
        row["title"] = str(it["title"])[:300]
    return row


def _review_place(items: list) -> dict:
    first = items[0] if items and isinstance(items[0], dict) else {}
    info = first.get("placeInfo") if isinstance(first.get("placeInfo"), dict) else first
    return {"name": _first(info, "title", "placeName", "businessName", "name") or "",
            "place_id": str(_first(info, "placeId", "businessId", "locationId", "id") or ""),
            "address": _first(info, "address", "businessAddress") or "",
            "rating": _first(info, "totalScore", "overallRating", "rating"),
            "reviews_count": _first(info, "reviewsCount", "numberOfReviews", "reviewCount"),
            "url": _first(info, "url", "webUrl", "businessUrl") or ""}


def _place_row(it: dict, index: int) -> dict:
    website = _first(it, "website") or ""
    location = it.get("location") if isinstance(it.get("location"), dict) else {}
    claimed = None
    if "claimThisBusiness" in it:
        claimed = not it["claimThisBusiness"]
    return {
        "name": _first(it, "title", "name") or "",
        "category": _first(it, "categoryName") or "",
        "address": _first(it, "address") or "",
        "phone": _first(it, "phone", "phoneUnformatted") or "",
        "website": website,
        "domain": _host(website) if website else "",
        "rating": it.get("totalScore"),
        "reviews_count": it.get("reviewsCount"),
        "place_id": _first(it, "placeId") or "",
        "latitude": location.get("lat"),
        "longitude": location.get("lng"),
        "claimed": claimed,
        "position": it.get("rank") or index + 1,
    }


def _date_text(d) -> str:
    if isinstance(d, dict):
        if d.get("text"):
            return str(d["text"])
        year, month = d.get("year"), d.get("month")
        if year and month:
            return f"{year}-{int(month):02d}"
        return str(year) if year else ""
    return str(d) if d else ""


def _person(it: dict) -> dict:
    roles = []
    for e in it.get("experience") or []:
        if not isinstance(e, dict):
            continue
        roles.append({
            "title": _first(e, "position", "title") or "",
            "company": _first(e, "companyName", "company") or "",
            "company_linkedin_url": _first(e, "companyLinkedinUrl") or "",
            "location": _first(e, "location") or "",
            "employment_type": _first(e, "employmentType") or "",
            "start": _date_text(e.get("startDate")),
            "end": _date_text(e.get("endDate")),
            "duration": _first(e, "duration") or "",
            "description": str(_first(e, "description") or "")[:1000],
        })
    current = it.get("currentPosition")
    current = current[0] if isinstance(current, list) and current and isinstance(current[0], dict) else {}
    location = it.get("location")
    if isinstance(location, dict):
        parsed = location.get("parsed") if isinstance(location.get("parsed"), dict) else {}
        location = _first(location, "linkedinText", "text") or _first(parsed, "text") or ""
    first_name, last_name = it.get("firstName") or "", it.get("lastName") or ""
    company_name = _first(current, "companyName") or (roles[0]["company"] if roles else "")
    person = {
        "name": " ".join(x for x in (first_name, last_name) if x).strip(),
        "first_name": first_name,
        "last_name": last_name,
        "headline": _first(it, "headline") or "",
        "about": str(_first(it, "about", "summary") or "")[:2000],
        "location": location or "",
        "linkedin_url": _first(it, "linkedinUrl") or "",
        "public_identifier": _first(it, "publicIdentifier") or "",
        "current_title": roles[0]["title"] if roles else "",
        "current_company": company_name,
        "photo_url": _first(it, "photo") or _first(it.get("profilePicture") or {}, "url") or "",
        "industry": _name_of(it.get("industry")),
        "country_code": (_first(it["location"], "countryCode") or "") if isinstance(it.get("location"), dict) else "",
        "websites": [str(w) for w in it.get("websites") or [] if w],
        "followers": it.get("followerCount"),
        "connections": it.get("connectionsCount"),
        "open_to_work": bool(it.get("openToWork")),
        "hiring": bool(it.get("hiring")),
        "premium": bool(it.get("premium")),
        "verified": bool(it.get("verified")),
        "influencer": bool(it.get("influencer")),
    }
    company = {"name": company_name,
               "linkedin_url": _first(current, "companyLinkedinUrl")
                               or (roles[0]["company_linkedin_url"] if roles else "")}
    education = [{"school": _first(e, "schoolName", "title") or "",
                  "school_linkedin_url": _first(e, "schoolLinkedinUrl") or "",
                  "degree": _first(e, "degree") or "",
                  "field_of_study": _first(e, "fieldOfStudy") or "",
                  "start": _date_text(e.get("startDate")),
                  "end": _date_text(e.get("endDate")),
                  "description": str(_first(e, "description") or "")[:500]}
                 for e in _dicts(it.get("education"))]
    return {"person": person, "role_history": roles, "company": company, "education": education,
            "skills": [s for s in (_name_of(x) for x in it.get("skills") or []) if s],
            "languages": [{"name": _name_of(x), "proficiency": _first(x, "proficiency") or "" if isinstance(x, dict) else ""}
                          for x in it.get("languages") or [] if _name_of(x)],
            "certifications": _section(it.get("certifications"), issuer=("issuedBy", "authority", "issuer"),
                                       date=("issuedAt", "issuedOn", "startDate"), url=("link", "url")),
            "honors": _section(it.get("honorsAndAwards"), issuer=("issuedBy", "issuer"), date=("issuedAt", "issuedOn")),
            "projects": _section(it.get("projects"), date=("startDate",), url=("link", "url")),
            "publications": _section(it.get("publications"), issuer=("publishedBy", "publisher"),
                                     date=("publishedAt", "publishedOn"), url=("link", "url")),
            "volunteering": _section(it.get("volunteering"), title=("role", "position", "title"),
                                     issuer=("organizationName", "companyName", "organization"), date=("startDate",)),
            "recommendations_count": len(_dicts(it.get("receivedRecommendations")))}


def _dicts(v) -> list[dict]:
    return [x for x in v or [] if isinstance(x, dict)] if isinstance(v, list) else []


def _name_of(x) -> str:
    """A skill or language arrives as a string or as {name, ...}."""
    if isinstance(x, dict):
        return str(_first(x, "name", "title") or "")
    return str(x or "")


def _section(v, *, title=("title", "name"), issuer=(), date=(), url=()) -> list[dict]:
    """One profile section (certifications, projects...) as small uniform rows."""
    rows = []
    for x in _dicts(v)[:50]:
        row = {"title": str(_first(x, *title) or "")}
        if issuer:
            row["issuer"] = str(_first(x, *issuer) or "")
        if date:
            row["date"] = _date_text(_first(x, *date))
        if url:
            row["url"] = str(_first(x, *url) or "")
        row["description"] = str(_first(x, "description") or "")[:500]
        if row["title"]:
            rows.append(row)
    return rows


def _company_row(it: dict) -> dict:
    rng = it.get("employeeCountRange") if isinstance(it.get("employeeCountRange"), dict) else {}
    start, end = rng.get("start"), rng.get("end")
    employee_range = f"{start}-{end}" if start and end else (f"{start}+" if start else "")
    locations = [loc for loc in it.get("locations") or [] if isinstance(loc, dict)]
    hq = next((loc for loc in locations if loc.get("headquarter")), locations[0] if locations else {})
    parsed = hq.get("parsed") if isinstance(hq.get("parsed"), dict) else {}
    location = _first(parsed, "text") or ", ".join(
        str(hq[k]) for k in ("city", "geographicArea", "country") if hq.get(k))
    headquarters = {"city": _first(hq, "city") or _first(parsed, "city") or "",
                    "state": _first(parsed, "state") or _first(hq, "geographicArea") or "",
                    "country": _first(parsed, "country") or _first(hq, "country") or ""}
    specialties = it.get("specialities") or it.get("specialties") or []
    industry = _first(it, "industry") or ""
    industries = it.get("industries")
    if not industry and isinstance(industries, list) and industries:
        industry = industries[0].get("name", "") if isinstance(industries[0], dict) else str(industries[0])
    founded = it.get("foundedOn")
    website = _first(it, "website") or ""
    name = _first(it, "name") or ""
    return {
        "name": name,
        "domain": company_domain(_registrable(_host(website)), website, name) if website else "",
        "website": website,
        "linkedin_url": str(_first(it, "linkedinUrl") or "").rstrip("/"),
        "universal_name": _first(it, "universalName") or "",
        "tagline": _first(it, "tagline") or "",
        "description": str(_first(it, "description") or "")[:2000],
        "industry": industry,
        "employee_count": it.get("employeeCount"),
        "employee_range": employee_range,
        "followers": it.get("followerCount"),
        "founded": founded.get("year") if isinstance(founded, dict) else founded,
        "type": _first(it, "companyType") or "",
        "location": location or "",
        "headquarters": headquarters,
        "specialties": [str(x) for x in specialties] if isinstance(specialties, list) else [],
    }


def _person_row(it: dict) -> dict:
    loc = it.get("location") if isinstance(it.get("location"), dict) else {}
    cur = it.get("currentPosition") if isinstance(it.get("currentPosition"), dict) else {}
    if isinstance(it.get("currentPosition"), list) and it["currentPosition"]:
        cur = it["currentPosition"][0] if isinstance(it["currentPosition"][0], dict) else {}
    cur = it.get("_matched_position") or cur
    company = cur.get("companyName") or cur.get("company") or ""
    if isinstance(company, dict):
        company = company.get("name") or ""
    return {
        "name": " ".join(x for x in (it.get("firstName"), it.get("lastName")) if x) or _first(it, "name", "fullName") or "",
        "first_name": it.get("firstName") or "", "last_name": it.get("lastName") or "",
        "headline": it.get("headline") or "",
        "location": _first(loc, "linkedinText", "text") or (it.get("location") if isinstance(it.get("location"), str) else "") or "",
        "current_title": _first(cur, "title", "position") or "",
        "current_company": company,
        "company_linkedin_url": cur.get("companyLinkedinUrl") or "",
        "quality_flags": (["missing_current_title"] if not str(_first(cur, "title", "position") or "").strip() else [])
                         + (["retirement_mentioned"] if re.search(r"\bretired\b", str(_first(cur, "title", "position") or "") + " " + str(it.get("headline") or ""), re.I) else []),
        "current_positions": [{"company": p.get("companyName") or p.get("company") or "",
                               "title": _first(p, "title", "position") or "",
                               "company_linkedin_url": p.get("companyLinkedinUrl") or "",
                               "company_id": str(p.get("companyId") or "")}
                              for p in apify_people.current_roles(it)],
        "linkedin_url": _first(it, "linkedinUrl", "url", "profileUrl") or "",
        "email": it.get("email") or "",
    }


def _job_row(it: dict) -> dict:
    company = it.get("company") if isinstance(it.get("company"), dict) else {}
    loc = it.get("location") if isinstance(it.get("location"), dict) else {}
    parsed = loc.get("parsed") if isinstance(loc.get("parsed"), dict) else {}
    return {
        "title": it.get("title") or "",
        "company": company.get("name") or (it.get("companyName") or ""),
        "company_url": company.get("linkedinUrl") or "",
        "location": parsed.get("text") or loc.get("text") or (it.get("location") if isinstance(it.get("location"), str) else "") or "",
        "posted_at": _first(it, "postedDate", "postedAt") or "",
        "url": _first(it, "linkedinUrl", "url") or "",
        "employment_type": it.get("employmentType") or "",
        "experience_level": it.get("experienceLevel") or "",
        "description": str(it.get("descriptionText") or it.get("description") or "")[:1500],
    }
