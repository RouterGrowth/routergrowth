"""Live DataForSEO adapter (2026-09-01): the SEO, AEO, local and news backbone."""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from urllib.parse import urlparse

import httpx

from .. import search_filters
from ..catalog import CAPABILITIES
from ..config import get_settings
from ..errors import err
from ..pricing import per_result, price
from .base import Outcome, Quote, RawProviderResponse, Secret
from .dataforseo_locations import DEFAULT_LANGUAGES, Location, market_list, resolve as resolve_location

API_BASE = "https://api.dataforseo.com/v3"
TIMEOUT_S = 90
RETRY_WAIT_S = 2.0
TRANSIENT_HTTP = {429, 500, 502, 503, 504}
TRANSIENT_TASK_CODES = {40202, 40209, 40210}
DEFAULT_LOCATION = "United States"
DEFAULT_LOCATION_CODE = 2840
DEFAULT_LANGUAGE = "en"
LANGUAGE_CODE_RE = re.compile(r"([A-Za-z]{2})(?:-([A-Za-z]{2}))?")

LOCATED = {"seo.serp", "web.search", "seo.keywords", "seo.domain_overview", "seo.ranked_keywords",
           "seo.competitors", "local.places", "news.search", "aeo.keywords", "aeo.mentions"}

SERP_ENGINES = {
    "google": "/serp/google/organic/live/advanced",
    "bing": "/serp/bing/organic/live/regular",
}

ASSISTANTS: dict[str, tuple[str, list[str]]] = {
    "chatgpt": ("/ai_optimization/chat_gpt/llm_responses/live",
                ["gpt-4o-mini", "gpt-4.1-mini", "gpt-5-mini", "gpt-4o"]),
    "claude": ("/ai_optimization/claude/llm_responses/live",
               ["claude-sonnet-4-5", "claude-sonnet-4", "claude-3-7-sonnet", "claude-3-5-haiku"]),
    "gemini": ("/ai_optimization/gemini/llm_responses/live",
               ["gemini-2.5-flash", "gemini-2.0-flash", "gemini-2.5-pro"]),
    "perplexity": ("/ai_optimization/perplexity/llm_responses/live",
                   ["sonar", "sonar-pro"]),
}
MAX_OUTPUT_TOKENS = 2048
REASONING_REJECTS: dict[str, tuple[str, ...]] = {"chatgpt": ("temperature", "force_web_search")}
REASONING_NAME = re.compile(r"^(o\d|gpt-([5-9]|\d{2}))")

ENDPOINTS: dict[str, list[str]] = {
    "seo.serp": [SERP_ENGINES["google"]],
    "web.search": [SERP_ENGINES["google"]],
    "seo.keywords": ["/dataforseo_labs/google/keyword_suggestions/live"],
    "seo.backlinks": ["/backlinks/summary/live", "/backlinks/backlinks/live"],
    "seo.domain_overview": ["/dataforseo_labs/google/domain_rank_overview/live"],
    "seo.ranked_keywords": ["/dataforseo_labs/google/ranked_keywords/live"],
    "seo.competitors": ["/dataforseo_labs/google/competitors_domain/live"],
    "seo.page_audit": ["/on_page/instant_pages"],
    "company.technologies": ["/domain_analytics/technologies/domain_technologies/live"],
    "aeo.answer": [ASSISTANTS["chatgpt"][0]],
    "local.places": ["/serp/google/maps/live/advanced"],
    "news.search": ["/serp/google/news/live/advanced"],
    "aeo.keywords": ["/ai_optimization/ai_keyword_data/keywords_search_volume/live"],
    "aeo.mentions": ["/ai_optimization/llm_mentions/search/live"],
}
LABS = {cap for cap, paths in ENDPOINTS.items() if all(p.startswith("/dataforseo_labs/") for p in paths)}
MARKET_FAMILY: dict[str, str] = {**{cap: "labs" for cap in LABS}, "aeo.mentions": "mentions"}

PLATFORMS: dict[str, list[str]] = {
    "seo.serp": list(SERP_ENGINES),
    "aeo.answer": list(ASSISTANTS),
    "aeo.mentions": ["google", "chatgpt"],
}
MENTION_PLATFORMS = {"google": "google", "chatgpt": "chat_gpt"}

LIMITS: dict[str, int] = {
    "seo.serp": 10, "web.search": 10, "seo.keywords": 20, "seo.backlinks": 20,
    "seo.ranked_keywords": 20, "seo.competitors": 10, "local.places": 20,
    "news.search": 10, "aeo.mentions": 10,
}
MAX_LIMIT: dict[str, int] = {"seo.serp": 10, "web.search": 10, "local.places": 100,
                             "news.search": 100}
EXTRA_ROWS: dict[str, int] = {"seo.competitors": 1}

VERIFIED: set[str] = set(ENDPOINTS)

COST_USD: dict[str, tuple[float, float]] = {
    "seo.serp":             (0.0, 0.0),
    "web.search":           (0.0, 0.0),
    "seo.keywords":         (0.0, 0.0),
    "seo.backlinks":        (0.0, 0.0),
    "seo.domain_overview":  (0.0, 0.0),
    "seo.ranked_keywords":  (0.0, 0.0),
    "seo.competitors":      (0.0, 0.0),
    "seo.page_audit":       (0.0, 0.0),
    "company.technologies": (0.0, 0.0),
    "aeo.answer":           (0.0, 0.0),
    "local.places":         (0.0, 0.0),
    "news.search":          (0.0, 0.0),
    "aeo.keywords":         (0.0, 0.0),
    "aeo.mentions":         (0.0, 0.0),
}
PRICING: dict[str, dict[str, int]] = {cap: {"base": price(b), "per_result": per_result(r),
                                            **({"extra_rows": EXTRA_ROWS[cap]} if cap in EXTRA_ROWS else {})}
                                      for cap, (b, r) in COST_USD.items()}

ASSISTANT_COST_USD: dict[str, float] = {"chatgpt": 0.0, "claude": 0.0, "gemini": 0.0, "perplexity": 0.0}
ASSISTANT_PRICING: dict[str, int] = {k: price(v) for k, v in ASSISTANT_COST_USD.items()}
PRICING["aeo.answer"] = {**PRICING["aeo.answer"],
                         "by_platform": {k: {"base": v, "per_result": 0} for k, v in ASSISTANT_PRICING.items()}}

OPERATOR_RE = re.compile(r"\b(allinanchor|allintext|allintitle|allinurl|cache|define|definition|filetype|id|inanchor|"
                         r"info|intext|intitle|inurl|link|site):", re.IGNORECASE)
OPERATOR_MULTIPLIER = 5

_POSITIVE_CHECKS = {
    "is_https", "is_www", "canonical", "has_micromarkup", "has_html_doctype",
    "seo_friendly_url", "seo_friendly_url_characters_check", "seo_friendly_url_dynamic_check",
    "seo_friendly_url_keywords_check", "seo_friendly_url_relative_length_check",
    "has_meta_title", "no_doctype", "is_http",
}


def _limit(capability: str, payload: dict) -> int:
    n = int(payload.get("limit") or LIMITS.get(capability, 10))
    return max(1, min(n, MAX_LIMIT.get(capability, 1000)))


def _rows(capability: str, payload: dict) -> int:
    """Rows asked of the provider, and billed by it. competitors_domain lists
    the target itself first and counts it: one more than the caller's limit,
    or a limit of 10 delivers 9 competitors (2026-10-11: limit 1 came back
    empty and charged)."""
    n = _limit(capability, payload)
    return min(n + EXTRA_ROWS[capability], 1000) if capability in EXTRA_ROWS else n


def _language_code(language: str) -> str | None:
    """"fr", or "zh-TW" in the provider's casing; None for a language name."""
    m = LANGUAGE_CODE_RE.fullmatch(language)
    return m[1].lower() + (f"-{m[2].upper()}" if m[2] else "") if m else None


def _locale(payload: dict) -> dict:
    """location/language input → DataForSEO fields. A numeric location is a
    location_code; a two-letter language is a language_code."""
    out: dict = {}
    location = str(payload.get("location") or "").strip()
    if location.isdigit():
        out["location_code"] = int(location)
    else:
        out["location_name"] = location or DEFAULT_LOCATION
    language = str(payload.get("language") or "").strip()
    if not language:
        out["language_code"] = DEFAULT_LANGUAGE
    elif _language_code(language):
        out["language_code"] = _language_code(language)
    else:
        out["language_name"] = language
    return out


def _locate(payload: dict) -> tuple[dict, Location | None]:
    """Resolve a free-text `location` to the provider's list. Numeric codes and
    empty values pass through; so does text naming no known country (the
    provider then judges it, as before)."""
    text = str(payload.get("location") or "").strip()
    if not text or text.isdigit():
        return payload, None
    loc = resolve_location(text)
    if loc is None:
        return payload, None
    return {**payload, "location": str(loc.code) if loc.code else loc.name}, loc


def _market(capability: str, payload: dict, location: Location | None) -> tuple[dict, Location | None]:
    """Labs and LLM mentions hold countries only, each in one to three
    languages, and answer any other pair with 40501 (which the provider counts
    against the account: its notice of 2026-10-11 followed a few hundred
    France runs that each sent English first). So the pair is settled against
    the provider's own list before the call: a city or region steps up to its
    country, and a language left to the default becomes the country's own
    when there is no English there. A country or a language the list does not
    hold is refused here, with what it does hold, instead of by the provider
    (ChatGPT mentions exist for United States / English only). Without the
    list, _fallback steps as before."""
    family = MARKET_FAMILY[capability]
    platform = str(payload.get("platform") or "google").lower()
    source = MENTION_PLATFORMS.get(platform, platform) if family == "mentions" else "google"
    text = str(payload.get("location") or "").strip()
    sent = str(payload.get("language") or "").strip()
    defaulted = sent.lower() in ("", DEFAULT_LANGUAGE)
    listing = {} if not text and defaulted else market_list(family)
    if not listing:
        return payload, location
    if location and location.country_code and location.code != location.country_code and location.code not in listing:
        location = location.at_country()
        payload = {**payload, "location": str(location.code)}
        text = payload["location"]
    if text and not text.isdigit():
        return payload, location
    code = int(text) if text else DEFAULT_LOCATION_CODE
    market = listing.get(code) or {}
    languages = (market.get("languages") or {}).get(source, ())
    scope = f"{capability} on {platform}" if family == "mentions" else capability
    place = (location.name if location else "") or market.get("name") or f"location {code}"
    if not languages:
        held = [m["name"] for m in listing.values() if m["languages"].get(source)]
        where = f"for {', '.join(held)} only" if len(held) <= 3 else f"in {len(held)} countries"
        raise err("invalid_request", f"dataforseo serves {scope} {where}; {place} is not one of them.")
    if not defaulted:
        if _language_code(sent) and _language_code(sent) not in languages:
            raise err("invalid_request", f"dataforseo holds {place} in {', '.join(languages)} for {scope}; not '{sent}'.")
        return payload, location
    if DEFAULT_LANGUAGE in languages:
        return payload, location
    preferred = DEFAULT_LANGUAGES.get(location.country_iso if location else market["iso"])
    language = preferred if preferred in languages else languages[0]
    if location is None:
        location = Location(input=text, code=code, name=market["name"], type="Country",
                            country_iso=market["iso"], country_code=code, country_name=market["name"],
                            matched=True)
    return {**payload, "language": language}, location.with_language(language)


def _field_rejected(body: dict, field: str) -> bool:
    """40501 Invalid Field on `field`: the endpoint family does not take that
    location code, or holds no data in that language for the location."""
    code, message = DataForSEOAdapter._task_error(body)
    return code == 40501 and field in message.lower()


def _fallback(payload: dict, location: Location, body: dict) -> tuple[dict, Location] | None:
    """The next thing to try after a refused task, or None when there is none:
    the country instead of a city or region, then the country's own language
    when the caller left the language to the default."""
    if location.country_code and location.code != location.country_code and _field_rejected(body, "location"):
        location = location.at_country()
        return {**payload, "location": str(location.code)}, location
    language = DEFAULT_LANGUAGES.get(location.country_iso)
    sent = str(payload.get("language") or "").strip().lower()
    if (language and _field_rejected(body, "language") and location.language is None
            and sent in ("", DEFAULT_LANGUAGE) and language != DEFAULT_LANGUAGE):
        return {**payload, "language": language}, location.with_language(language)
    return None


def _clean_domain(domain: str) -> str:
    d = str(domain).strip().lower()
    for prefix in ("https://", "http://"):
        d = d.removeprefix(prefix)
    return d.removeprefix("www.").split("/")[0]


def _serp_task(p: dict) -> dict:
    return {"keyword": p.get("keyword") or p.get("query"), **_locale(p),
            "depth": 10, "device": "desktop"}


def _web_search_task(p: dict) -> dict:
    return {**_serp_task(p), "keyword": search_filters.google_query(p)}


def _keywords_task(p: dict) -> dict:
    return {"keyword": str(p["keyword"]).lower(), **_locale(p),
            "limit": _limit("seo.keywords", p),
            "include_seed_keyword": True, "include_serp_info": False}


def _backlinks_summary_task(p: dict) -> dict:
    return {"target": _clean_domain(p["domain"]), "include_subdomains": True}


def _backlinks_rows_task(p: dict) -> dict:
    return {"target": _clean_domain(p["domain"]), "include_subdomains": True,
            "mode": "one_per_domain", "limit": _limit("seo.backlinks", p),
            "order_by": ["rank,desc"]}


def _domain_overview_task(p: dict) -> dict:
    return {"target": _clean_domain(p["domain"]), **_locale(p)}


def _ranked_keywords_task(p: dict) -> dict:
    return {"target": _clean_domain(p["domain"]), **_locale(p),
            "limit": _limit("seo.ranked_keywords", p),
            "order_by": ["keyword_data.keyword_info.search_volume,desc"],
            "item_types": ["organic"]}


def _competitors_task(p: dict) -> dict:
    return {"target": _clean_domain(p["domain"]), **_locale(p),
            "limit": _rows("seo.competitors", p), "exclude_top_domains": True,
            "item_types": ["organic"]}


def _page_audit_task(p: dict) -> dict:
    return {"url": p["url"], "enable_javascript": False, "load_resources": False,
            "check_spell": False, "validate_micromarkup": False}


def _technologies_task(p: dict) -> dict:
    return {"target": _clean_domain(p["domain"])}


def _country_iso(text) -> str:
    """The two-letter country for an assistant's web search: a code passes
    through, a country or place name ("United States", "Lyon, France")
    resolves to its country."""
    text = str(text or "").strip()
    if not text:
        return ""
    if len(text) == 2 and text.isalpha():
        return text.upper()
    loc = resolve_location(text)
    return (loc.country_iso or "").upper() if loc else ""


def _aeo_task(p: dict) -> dict:
    assistant = str(p.get("assistant") or "chatgpt").lower()
    model, web = _resolve_model(assistant, p.get("model"))
    task = {"user_prompt": str(p["prompt"])[:500], "model_name": model,
            "web_search": web, "max_output_tokens": MAX_OUTPUT_TOKENS, "temperature": 0.2}
    if web and assistant in ("chatgpt", "claude"):
        task["force_web_search"] = True
    country = _country_iso(p.get("location"))
    if country and web and assistant != "gemini":
        task["web_search_country_iso_code"] = country
    rejected = REASONING_REJECTS.get(assistant, ())
    if rejected and _reasoning(assistant, model):
        for field in rejected:
            task.pop(field, None)
    return task


def _places_task(p: dict) -> dict:
    return {"keyword": p["query"], **_locale(p), "depth": max(20, _limit("local.places", p))}


def _news_task(p: dict) -> dict:
    return {"keyword": p["query"], **_locale(p), "depth": max(10, _limit("news.search", p))}


def _aeo_keywords_task(p: dict) -> dict:
    kws = p.get("keywords") or ([p["keyword"]] if p.get("keyword") else [])
    return {"keywords": [str(k)[:250] for k in kws][:100], **_locale(p)}


def _aeo_mentions_task(p: dict) -> dict:
    target: dict = {"search_filter": "include", "search_scope": ["any"]}
    if p.get("domain"):
        target["domain"] = _clean_domain(p["domain"])
    else:
        target.update({"keyword": str(p["keyword"])[:250], "match_type": "word_match"})
    return {"target": [target], "platform": MENTION_PLATFORMS[str(p.get("platform") or "google").lower()],
            "limit": _limit("aeo.mentions", p), **_locale(p)}


BUILDERS: dict[str, list] = {
    "seo.serp": [_serp_task],
    "web.search": [_web_search_task],
    "seo.keywords": [_keywords_task],
    "seo.backlinks": [_backlinks_summary_task, _backlinks_rows_task],
    "seo.domain_overview": [_domain_overview_task],
    "seo.ranked_keywords": [_ranked_keywords_task],
    "seo.competitors": [_competitors_task],
    "seo.page_audit": [_page_audit_task],
    "company.technologies": [_technologies_task],
    "aeo.answer": [_aeo_task],
    "local.places": [_places_task],
    "news.search": [_news_task],
    "aeo.keywords": [_aeo_keywords_task],
    "aeo.mentions": [_aeo_mentions_task],
}


def paths_for(capability: str, payload: dict) -> list[str]:
    """Endpoint paths for this request (engine / assistant aware)."""
    if capability == "seo.serp":
        return [SERP_ENGINES[str(payload.get("engine") or "google").lower()]]
    if capability == "aeo.answer":
        return [ASSISTANTS[str(payload.get("assistant") or "chatgpt").lower()][0]]
    return ENDPOINTS[capability]


@lru_cache(maxsize=8)
def _models_for(assistant: str) -> tuple[tuple, ...]:
    """(model_name, web_search_supported, reasoning) for an assistant, from the
    free listing call, cached per process. reasoning is None when the listing
    does not say."""
    path = ASSISTANTS[assistant][0].replace("/live", "/models")
    settings = get_settings()
    try:
        r = httpx.get(f"{API_BASE}{path}", auth=(settings.dataforseo_login, settings.dataforseo_password),
                      timeout=20)
        out = []
        for task in (r.json().get("tasks") or []):
            for res in task.get("result") or []:
                if isinstance(res, dict) and res.get("model_name"):
                    flag = res.get("web_search_supported")
                    if flag is None:
                        flag = res.get("web_search")
                    out.append((res["model_name"], bool(flag) if flag is not None else True, res.get("reasoning")))
        return tuple(out)
    except Exception:
        return ()


def _reasoning(assistant: str, model: str) -> bool:
    """Whether the assistant's listing marks this model reasoning: true; by
    name when the listing is out of reach or does not say."""
    for entry in _models_for(assistant):
        if entry[0] == model and len(entry) > 2 and entry[2] is not None:
            return bool(entry[2])
    return bool(REASONING_NAME.match(model))


def _resolve_model(assistant: str, requested: str | None) -> tuple[str, bool]:
    """(model_name, web_search) — the answer must be able to cite, so among the
    preferred family we take a web-search-capable model first."""
    listed = _models_for(assistant)
    available = {entry[0]: entry[1] for entry in listed}
    if requested:
        if not available or requested in available:
            return requested, available.get(requested, True)
        raise err("invalid_request",
                  f"Unknown model '{requested}' for {assistant}. Available: {', '.join(list(available)[:12])}.")
    if not available:
        return ASSISTANTS[assistant][1][0], True
    for name in ASSISTANTS[assistant][1]:
        pattern = re.compile(rf"^{re.escape(name)}(-\d{{4}}-?\d{{2}}-?\d{{2}})?$")
        family = [m for m in available if pattern.match(m)]
        with_web = [m for m in family if available[m]]
        if with_web:
            return with_web[0], True
    any_web = [entry[0] for entry in listed if entry[1]]
    if any_web:
        return any_web[0], True
    for name in ASSISTANTS[assistant][1]:
        if name in available:
            return name, False
    return listed[0][0], False


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


GOTO_TIMEOUT_S = 3
GOTO_WORKERS = 10
GOTO_CAPABILITIES = {"seo.serp", "web.search"}
BREADCRUMB_HOST = re.compile(r"^https?://([^\s/\u203a]+)")


def _is_google_home(url) -> bool:
    return urlparse(str(url or "")).netloc.lower() in ("google.com", "www.google.com")


def _is_goto(url) -> bool:
    return _is_google_home(url) and urlparse(str(url)).path == "/goto"


def _goto_target(url: str) -> str | None:
    """Where a goto link leads, read from its redirect without visiting the page itself."""
    try:
        r = httpx.get(url.replace("://google.com/", "://www.google.com/", 1), timeout=GOTO_TIMEOUT_S, follow_redirects=False)
    except httpx.HTTPError:
        return None
    target = r.headers.get("location") or ""
    if not r.is_redirect or not target.startswith(("http://", "https://")) or _is_google_home(target):
        return None
    return target


def _unwrap_goto_links(body: dict) -> None:
    """Give wrapped organic results and AI Overview sources their real url and domain, in place."""
    wrapped = []
    for it in _items(body):
        if it.get("type") == "organic" and _is_goto(it.get("url")):
            wrapped.append(it)
        elif it.get("type") == "ai_overview":
            wrapped += [r for r in it.get("references") or [] if isinstance(r, dict) and _is_goto(r.get("url"))]
    if not wrapped:
        return
    with ThreadPoolExecutor(max_workers=GOTO_WORKERS, thread_name_prefix="goto") as pool:
        targets = list(pool.map(_goto_target, [w["url"] for w in wrapped]))
    for w, target in zip(wrapped, targets):
        if target:
            w["url"] = target
            w["domain"] = urlparse(target).netloc.lower()
        else:
            m = BREADCRUMB_HOST.match(str(w.get("breadcrumb") or ""))
            w["domain"] = m.group(1).lower() if m else ""


def _transient(code: int, body: dict) -> bool:
    """A rate limit or server error worth one retry on the same provider."""
    if code in TRANSIENT_HTTP:
        return True
    for scope in (body, _task(body) or {}):
        if isinstance(scope, dict) and scope.get("status_code") in TRANSIENT_TASK_CODES:
            return True
    return False


def _task(body: dict) -> dict | None:
    tasks = body.get("tasks") if isinstance(body, dict) else None
    return tasks[0] if isinstance(tasks, list) and tasks and isinstance(tasks[0], dict) else None


def _result(body: dict) -> dict | None:
    task = _task(body) or {}
    res = task.get("result")
    return res[0] if isinstance(res, list) and res and isinstance(res[0], dict) else None


def _items(body: dict) -> list:
    res = _result(body) or {}
    items = res.get("items")
    return items if isinstance(items, list) else []


class DataForSEOAdapter:
    provider_slug = "dataforseo"

    def __init__(self, price_micro: int):
        self.price_micro = price_micro

    def supported_capabilities(self) -> list[str]:
        return list(ENDPOINTS.keys())

    def validate_input(self, capability: str, payload: dict) -> dict:
        schema = CAPABILITIES[capability]["input_schema"]
        missing = [f for f in schema.get("required", []) if not payload.get(f)]
        if missing:
            raise err("invalid_request",
                      f"Missing required input field(s): {', '.join(missing)}.",
                      {"required": schema.get("required", [])})
        if capability not in ENDPOINTS:
            raise err("provider_not_available", f"dataforseo does not serve {capability}.")
        limit = payload.get("limit")
        if limit is not None and (not str(limit).isdigit() or int(limit) < 1 or int(limit) > 1000):
            raise err("invalid_request", "limit must be an integer between 1 and 1000.")
        if capability == "seo.serp":
            engine = str(payload.get("engine") or "google").lower()
            if engine not in SERP_ENGINES:
                raise err("provider_not_available",
                          f"dataforseo serves seo.serp on {', '.join(SERP_ENGINES)}; not '{engine}'.")
        if capability == "aeo.answer":
            assistant = str(payload.get("assistant") or "chatgpt").lower()
            if assistant not in ASSISTANTS:
                raise err("invalid_request",
                          f"assistant must be one of {', '.join(ASSISTANTS)}.")
        if capability == "seo.page_audit" and not str(payload["url"]).startswith(("http://", "https://")):
            raise err("invalid_request", "url must be absolute (start with http:// or https://).")
        if capability == "aeo.keywords" and not (payload.get("keywords") or payload.get("keyword")):
            raise err("invalid_request", "keywords (list) or keyword is required.")
        if capability == "aeo.mentions":
            if not (payload.get("domain") or payload.get("keyword")):
                raise err("invalid_request", "aeo.mentions needs a domain or a keyword.")
            if str(payload.get("platform") or "google").lower() not in MENTION_PLATFORMS:
                raise err("invalid_request", f"platform must be one of {', '.join(MENTION_PLATFORMS)}.")
        return payload

    def quote(self, capability: str, payload: dict) -> Quote:
        pricing = PRICING.get(capability)
        if not pricing:
            return Quote(price_micro=self.price_micro)
        if capability == "aeo.answer":
            assistant = str(payload.get("assistant") or "chatgpt").lower()
            return Quote(price_micro=ASSISTANT_PRICING.get(assistant, pricing["base"]))
        if capability in ("seo.serp", "web.search"):
            query = str(payload.get("keyword") or payload.get("query") or "") if capability == "seo.serp" else search_filters.google_query(payload)
            return Quote(price_micro=pricing["base"] * (OPERATOR_MULTIPLIER if OPERATOR_RE.search(query) else 1))
        if capability == "news.search":
            pages = -(-max(10, _limit(capability, payload)) // 10)
            query = str(payload.get("query") or "")
            return Quote(price_micro=pricing["base"] * pages * (OPERATOR_MULTIPLIER if OPERATOR_RE.search(query) else 1))
        if capability == "aeo.keywords":
            n = len(payload.get("keywords") or ([payload["keyword"]] if payload.get("keyword") else []))
            return Quote(price_micro=pricing["base"] + pricing["per_result"] * max(1, min(n, 100)))
        n = _rows(capability, payload) if pricing["per_result"] else 0
        return Quote(price_micro=pricing["base"] + pricing["per_result"] * n)

    def _post(self, path: str, task: dict, auth: tuple[str, str]) -> tuple[int, dict]:
        code, body = self._post_once(path, task, auth)
        if _transient(code, body):
            time.sleep(RETRY_WAIT_S)
            code, body = self._post_once(path, task, auth)
        return code, body

    def _post_once(self, path: str, task: dict, auth: tuple[str, str]) -> tuple[int, dict]:
        r = httpx.post(f"{API_BASE}{path}", json=[task], auth=auth, timeout=TIMEOUT_S)
        try:
            body = r.json() if r.content else {}
        except ValueError:
            body = {"raw": r.text[:500]}
        return r.status_code, body if isinstance(body, dict) else {"raw": body}

    def execute(self, capability: str, payload: dict, credential: Secret | None) -> RawProviderResponse:
        settings = get_settings()
        auth = (settings.dataforseo_login, settings.dataforseo_password)
        started = time.monotonic()
        responses: list[dict] = []
        status = 200
        location: Location | None = None
        if capability in LOCATED:
            payload, location = _locate(payload)
            if capability in MARKET_FAMILY:
                payload, location = _market(capability, payload, location)
        try:
            for path, build in zip(paths_for(capability, payload), BUILDERS[capability]):
                code, body = self._post(path, build(payload), auth)
                for _ in range(2):
                    step = _fallback(payload, location, body) if location and code < 400 else None
                    if step is None:
                        break
                    payload, location = step
                    code, body = self._post(path, build(payload), auth)
                responses.append({"path": path, "http_status": code, "body": body})
                if code >= 400:
                    status = code
                    break
        except httpx.TimeoutException:
            duration = int((time.monotonic() - started) * 1000)
            return RawProviderResponse(status_code=408, payload={"error": "dataforseo timed out",
                                                                  "responses": responses},
                                       duration_ms=duration)
        if capability in GOTO_CAPABILITIES and status < 400:
            for r in responses:
                _unwrap_goto_links(r["body"])
        duration = int((time.monotonic() - started) * 1000)
        extra = {"location": location.as_dict()} if location else {}
        return RawProviderResponse(status_code=status, payload={"responses": responses, **extra},
                                   duration_ms=duration)

    @staticmethod
    def _task_error(body: dict) -> tuple[int | None, str]:
        """(status_code, message) from the top level or the first task, when
        either reports something other than 20000."""
        for scope in (body, _task(body) or {}):
            code = scope.get("status_code")
            if isinstance(code, int) and code != 20000:
                return code, str(scope.get("status_message") or "")
        return None, ""

    def classify(self, capability: str, response: RawProviderResponse) -> Outcome:
        billing = CAPABILITIES[capability]["billing"]
        if response.status_code == 408:
            return Outcome("provider_timeout", billable=False, detail="dataforseo timed out")
        if response.status_code == 429:
            return Outcome("provider_rate_limited", billable=False, detail="dataforseo rate limit")
        if response.status_code in (401, 403):
            return Outcome("provider_error", billable=False,
                           detail="dataforseo rejected the platform credentials")
        if response.status_code >= 400:
            return Outcome("provider_error", billable=False,
                           detail=f"dataforseo HTTP {response.status_code}")
        bodies = [r.get("body", {}) for r in response.payload.get("responses", [])]
        if not bodies:
            return Outcome("provider_error", billable=False, detail="dataforseo returned nothing")
        for body in bodies:
            code, message = self._task_error(body)
            if code is not None:
                if code in (40202, 40209, 40210):
                    return Outcome("provider_rate_limited", billable=False,
                                   detail=f"dataforseo {code}: {message}"[:200])
                if code == 40102:
                    return Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                                   detail=f"dataforseo {code}: {message}"[:200])
                return Outcome("provider_error", billable=False,
                               detail=f"dataforseo {code}: {message}"[:200])
        no_match = Outcome("no_match", billable=bool(billing.get("bill_on_no_match")),
                           detail="dataforseo returned no results")
        return no_match if _is_empty(capability, bodies) else Outcome("succeeded", billable=True)

    def delivered_price_micro(self, capability: str, payload: dict, response: RawProviderResponse) -> int | None:
        """DataForSEO reports the exact cost of each task, rows included: the
        charge follows it (x the markup, at the floor) rather than the quote
        for the requested limit. A domain with 3 rows pays for 3, not 1,000."""
        cost, source = self.cost(capability, payload, response)
        return price(cost / 0) if source == "measured" and cost is not None else None

    def cost(self, capability: str, payload: dict, response: RawProviderResponse) -> tuple[int | None, str | None]:
        """DataForSEO reports the exact cost of every task: measured."""
        total = 0.0
        seen = False
        for r in response.payload.get("responses", []):
            for task in (r.get("body") or {}).get("tasks") or []:
                if isinstance(task, dict) and task.get("cost") is not None:
                    total += float(task["cost"])
                    seen = True
        return (round(total * 1_000_000), "measured") if seen else (None, None)

    def normalize(self, capability: str, response: RawProviderResponse) -> dict:
        bodies = [r.get("body", {}) for r in response.payload.get("responses", [])]
        fn = NORMALIZERS.get(capability)
        if fn is None:
            out = {"raw": bodies}
        elif capability == "seo.backlinks":
            out = fn(bodies[0], bodies[1] if len(bodies) > 1 else {})
        else:
            out = fn(bodies[0])
        location = response.payload.get("location")
        if location:
            out["location_resolved"] = location
        return out


def _is_empty(capability: str, bodies: list[dict]) -> bool:
    body = bodies[0]
    res = _result(body) or {}
    if capability in ("seo.serp", "web.search"):
        return not [i for i in _items(body) if i.get("type") == "organic"]
    if capability == "seo.keywords":
        seed = (res.get("seed_keyword_data") or {}).get("keyword_info") or {}
        return not _items(body) and seed.get("search_volume") is None
    if capability == "seo.backlinks":
        return not res or not (res.get("backlinks") or 0)
    if capability == "seo.domain_overview":
        items = _items(body)
        organic = ((items[0].get("metrics") or {}).get("organic") or {}) if items else {}
        return not (organic.get("count") or 0)
    if capability == "seo.ranked_keywords":
        return not _items(body)
    if capability == "seo.competitors":
        target = _clean_domain(res.get("target") or "")
        return not [i for i in _items(body) if _clean_domain(i.get("domain") or "") != target]
    if capability == "seo.page_audit":
        items = _items(body)
        return not items or not (items[0].get("status_code") or 0)
    if capability == "company.technologies":
        return not res or not res.get("domain")
    if capability == "aeo.answer":
        return not _answer_text(body).strip()
    if capability == "local.places":
        return not [i for i in _items(body) if i.get("type") == "maps_search"]
    if capability == "news.search":
        return not _news_rows(body)
    if capability in ("aeo.keywords", "aeo.mentions"):
        return not _items(body)
    return not res


def _normalize_serp(body: dict) -> dict:
    res = _result(body) or {}
    items = _items(body)
    results = []
    for it in items:
        if it.get("type") != "organic":
            continue
        results.append({
            "position": it.get("rank_absolute") or it.get("rank_group") or len(results) + 1,
            "title": _first(it, "title") or "",
            "url": _first(it, "url") or "",
            "domain": _first(it, "domain") or "",
            "snippet": _first(it, "description") or "",
        })
    features = sorted({it.get("type") for it in items if it.get("type") and it.get("type") != "organic"})
    ai_overview = next((it for it in items if it.get("type") == "ai_overview"), None)
    out = {
        "keyword": res.get("keyword") or "",
        "engine": "bing" if "bing" in str(res.get("check_url") or "") else "google",
        "results": results,
        "total_results": res.get("se_results_count"),
        "serp_features": features,
        "ai_overview_present": ai_overview is not None,
        "provider_items": len(results),
    }
    if ai_overview:
        refs = ai_overview.get("references") or []
        out["ai_overview_sources"] = [r.get("url") for r in refs if isinstance(r, dict) and r.get("url")][:20]
    return out


def _normalize_web_search(body: dict) -> dict:
    serp = _normalize_serp(body)
    return {"query": serp["keyword"],
            "results": [{"position": r["position"], "title": r["title"], "url": r["url"],
                         "snippet": r["snippet"]} for r in serp["results"]],
            "provider_items": serp["provider_items"]}


def _keyword_row(keyword: str, info: dict) -> dict:
    return {
        "keyword": keyword,
        "volume": info.get("search_volume"),
        "cpc": info.get("cpc"),
        "competition": info.get("competition"),
        "competition_level": info.get("competition_level"),
    }


def _normalize_keywords(body: dict) -> dict:
    res = _result(body) or {}
    seed_info = (res.get("seed_keyword_data") or {}).get("keyword_info") or {}
    ideas = []
    for it in _items(body):
        kw = it.get("keyword")
        if not kw:
            continue
        ideas.append(_keyword_row(kw, it.get("keyword_info") or {}))
    seed = _keyword_row(res.get("seed_keyword") or "", seed_info)
    return {
        "keyword": seed["keyword"],
        "volume": seed["volume"],
        "cpc": seed["cpc"],
        "competition": seed["competition"],
        "ideas": ideas,
        "provider_items": len(ideas),
    }


def _normalize_backlinks(summary_body: dict, rows_body: dict) -> dict:
    summary = _result(summary_body) or {}
    rows = []
    for it in _items(rows_body):
        rows.append({
            "url_from": _first(it, "url_from") or "",
            "domain_from": _first(it, "domain_from") or "",
            "url_to": _first(it, "url_to") or "",
            "anchor": _first(it, "anchor") or "",
            "dofollow": it.get("dofollow"),
            "rank": it.get("rank"),
            "domain_rank": it.get("domain_from_rank"),
            "first_seen": _first(it, "first_seen") or "",
        })
    return {
        "domain": summary.get("target") or "",
        "rank": summary.get("rank"),
        "backlinks": rows,
        "backlinks_total": summary.get("backlinks"),
        "referring_domains": summary.get("referring_domains"),
        "referring_domains_nofollow": summary.get("referring_domains_nofollow"),
        "referring_ips": summary.get("referring_ips"),
        "first_seen": summary.get("first_seen") or "",
        "provider_items": len(rows),
    }


def _positions(m: dict) -> dict:
    top3 = (m.get("pos_1") or 0) + (m.get("pos_2_3") or 0)
    return {
        "keywords": m.get("count"),
        "traffic": m.get("etv"),
        "traffic_cost": m.get("estimated_paid_traffic_cost"),
        "top_3": top3,
        "top_10": top3 + (m.get("pos_4_10") or 0),
        "new": m.get("is_new"), "up": m.get("is_up"), "down": m.get("is_down"), "lost": m.get("is_lost"),
    }


def _normalize_domain_overview(body: dict) -> dict:
    res = _result(body) or {}
    items = _items(body)
    metrics = (items[0].get("metrics") or {}) if items else {}
    return {
        "domain": res.get("target") or "",
        "organic": _positions(metrics.get("organic") or {}),
        "paid": _positions(metrics.get("paid") or {}),
        "location": res.get("location_code"),
        "language": res.get("language_code"),
    }


def _normalize_ranked_keywords(body: dict) -> dict:
    res = _result(body) or {}
    rows = []
    for it in _items(body):
        kd = it.get("keyword_data") or {}
        info = kd.get("keyword_info") or {}
        serp_item = (it.get("ranked_serp_element") or {}).get("serp_item") or {}
        rows.append({
            "keyword": kd.get("keyword") or "",
            "volume": info.get("search_volume"),
            "cpc": info.get("cpc"),
            "competition": info.get("competition"),
            "position": serp_item.get("rank_absolute") or serp_item.get("rank_group"),
            "url": serp_item.get("url") or "",
            "title": serp_item.get("title") or "",
            "traffic": serp_item.get("etv"),
        })
    return {"domain": res.get("target") or "", "total": res.get("total_count"),
            "keywords": rows, "provider_items": len(rows)}


def _normalize_competitors(body: dict) -> dict:
    res = _result(body) or {}
    target = _clean_domain(res.get("target") or "")
    asked = ((_task(body) or {}).get("data") or {}).get("limit")
    rows = []
    for it in _items(body):
        if _clean_domain(it.get("domain") or "") == target:
            continue
        if isinstance(asked, int) and len(rows) >= max(1, asked - 1):
            break
        full = (it.get("full_domain_metrics") or {}).get("organic") or {}
        shared = (it.get("metrics") or {}).get("organic") or {}
        rows.append({
            "domain": it.get("domain") or "",
            "shared_keywords": it.get("intersections"),
            "avg_position": it.get("avg_position"),
            "organic_keywords": full.get("count"),
            "organic_traffic": full.get("etv"),
            "shared_traffic": shared.get("etv"),
        })
    return {"domain": res.get("target") or "", "competitors": rows, "provider_items": len(rows)}


def _normalize_page_audit(body: dict) -> dict:
    items = _items(body)
    it = items[0] if items else {}
    meta = it.get("meta") or {}
    htags = meta.get("htags") or {}
    timing = it.get("page_timing") or {}
    checks = it.get("checks") or {}
    issues = sorted(k for k, v in checks.items() if v is True and k not in _POSITIVE_CHECKS)
    return {
        "url": it.get("url") or "",
        "status_code": it.get("status_code"),
        "score": it.get("onpage_score"),
        "title": meta.get("title") or "",
        "description": meta.get("description") or "",
        "canonical": meta.get("canonical") or "",
        "h1": htags.get("h1") or [],
        "h2": (htags.get("h2") or [])[:20],
        "links": {"internal": meta.get("internal_links_count"), "external": meta.get("external_links_count")},
        "images": meta.get("images_count"),
        "word_count": (meta.get("content") or {}).get("plain_text_word_count"),
        "timing_ms": {"time_to_interactive": timing.get("time_to_interactive"),
                      "dom_complete": timing.get("dom_complete"),
                      "download": timing.get("download_time")},
        "issues": issues,
        "checks": checks,
    }


def _normalize_technologies(body: dict) -> dict:
    res = _result(body) or {}
    techs = []
    for group, cats in (res.get("technologies") or {}).items():
        if not isinstance(cats, dict):
            continue
        for category, names in cats.items():
            for name in names or []:
                techs.append({"name": name, "category": category, "group": group})
    return {
        "company": {
            "domain": res.get("domain") or "",
            "title": res.get("title") or "",
            "description": res.get("description") or "",
            "domain_rank": res.get("domain_rank"),
            "country": res.get("country_iso_code"),
            "language": res.get("language_code"),
            "emails": res.get("emails") or [],
            "phones": res.get("phone_numbers") or [],
            "social_urls": res.get("social_graph_urls") or [],
        },
        "technologies": techs,
        "last_visited": res.get("last_visited") or "",
        "provider_items": len(techs),
    }


def _answer_text(body: dict) -> str:
    parts = []
    for it in _items(body):
        if it.get("type") == "reasoning":
            continue
        for sec in it.get("sections") or []:
            if sec.get("text"):
                parts.append(sec["text"])
    return "\n\n".join(parts)


def _normalize_aeo(body: dict) -> dict:
    res = _result(body) or {}
    sources, seen = [], set()
    for it in _items(body):
        for sec in it.get("sections") or []:
            for ann in sec.get("annotations") or []:
                url = ann.get("url")
                if url and url not in seen:
                    seen.add(url)
                    sources.append({"url": url, "title": ann.get("title") or ""})
    task_data = (_task(body) or {}).get("data") or {}
    answer = _answer_text(body)
    return {
        "prompt": task_data.get("user_prompt") or "",
        "model": res.get("model_name") or task_data.get("model_name") or "",
        "web_search": res.get("web_search"),
        "answer": answer,
        "sources": sources,
        "source_domains": sorted({re.sub(r"^www\.", "", re.sub(r"^https?://", "", s["url"]).split("/")[0])
                                  for s in sources}),
        "tokens": {"input": res.get("input_tokens"), "output": res.get("output_tokens")},
        "provider_items": len(sources),
    }


def _normalize_places(body: dict) -> dict:
    res = _result(body) or {}
    places = []
    for it in _items(body):
        if it.get("type") != "maps_search":
            continue
        rating = it.get("rating") or {}
        places.append({
            "name": it.get("title") or "",
            "category": it.get("category") or "",
            "address": it.get("address") or "",
            "phone": it.get("phone") or "",
            "website": it.get("url") or "",
            "domain": it.get("domain") or "",
            "rating": rating.get("value"),
            "reviews_count": rating.get("votes_count"),
            "place_id": it.get("place_id") or "",
            "latitude": it.get("latitude"),
            "longitude": it.get("longitude"),
            "claimed": it.get("is_claimed"),
            "position": it.get("rank_absolute"),
        })
    return {"query": res.get("keyword") or "", "places": places, "provider_items": len(places)}


def _news_rows(body: dict) -> list[dict]:
    rows = []
    for it in _items(body):
        t = it.get("type")
        if t == "news_search":
            rows.append({"title": it.get("title") or "", "url": it.get("url") or "",
                         "source": it.get("source") or it.get("domain") or "",
                         "domain": it.get("domain") or "", "snippet": it.get("snippet") or "",
                         "published_at": it.get("timestamp") or "",
                         "image_url": it.get("image_url") or ""})
        elif t == "top_stories":
            for sub in it.get("items") or []:
                rows.append({"title": sub.get("title") or "", "url": sub.get("url") or "",
                             "source": sub.get("source") or sub.get("domain") or "",
                             "domain": sub.get("domain") or "", "snippet": "",
                             "published_at": sub.get("timestamp") or sub.get("date") or "",
                             "image_url": sub.get("image_url") or ""})
    return rows


def _normalize_news(body: dict) -> dict:
    res = _result(body) or {}
    rows = _news_rows(body)
    return {"query": res.get("keyword") or "", "articles": rows, "provider_items": len(rows)}


def _normalize_aeo_keywords(body: dict) -> dict:
    rows = []
    for it in _items(body):
        rows.append({"keyword": it.get("keyword") or "",
                     "ai_search_volume": it.get("ai_search_volume"),
                     "monthly": [{"year": m.get("year"), "month": m.get("month"), "ai_search_volume": m.get("ai_search_volume")}
                                 for m in (it.get("ai_monthly_searches") or []) if isinstance(m, dict)][:12]})
    return {"keywords": rows, "provider_items": len(rows)}


def _normalize_aeo_mentions(body: dict) -> dict:
    res = _result(body) or {}
    rows = []
    for it in _items(body):
        sources = [{"title": s.get("title") or "", "domain": s.get("domain") or "", "url": s.get("url") or ""}
                   for s in (it.get("sources") or []) if isinstance(s, dict)]
        brands = [b.get("name") or b.get("brand") or str(b) for b in (it.get("brand_entities") or [])
                  if b] if isinstance(it.get("brand_entities"), list) else []
        rows.append({"question": it.get("question") or "",
                     "answer": str(it.get("answer") or "")[:2000],
                     "sources": sources, "source_domains": sorted({s["domain"] for s in sources if s["domain"]}),
                     "brands_mentioned": [str(b)[:80] for b in brands][:20],
                     "ai_search_volume": it.get("ai_search_volume"),
                     "last_seen": it.get("last_response_at") or ""})
    task_data = (_task(body) or {}).get("data") or {}
    target = (task_data.get("target") or [{}])[0] if isinstance(task_data.get("target"), list) else {}
    platform = {"chat_gpt": "chatgpt"}.get(str(task_data.get("platform") or res.get("platform") or ""),
                                          str(task_data.get("platform") or res.get("platform") or "google"))
    return {"target": target.get("domain") or target.get("keyword") or res.get("domain") or res.get("keyword") or "",
            "platform": platform, "total": res.get("total_count"), "mentions": rows, "provider_items": len(rows)}


NORMALIZERS = {
    "seo.serp": _normalize_serp,
    "web.search": _normalize_web_search,
    "seo.keywords": _normalize_keywords,
    "seo.backlinks": _normalize_backlinks,
    "seo.domain_overview": _normalize_domain_overview,
    "seo.ranked_keywords": _normalize_ranked_keywords,
    "seo.competitors": _normalize_competitors,
    "seo.page_audit": _normalize_page_audit,
    "company.technologies": _normalize_technologies,
    "aeo.answer": _normalize_aeo,
    "local.places": _normalize_places,
    "news.search": _normalize_news,
    "aeo.keywords": _normalize_aeo_keywords,
    "aeo.mentions": _normalize_aeo_mentions,
}
