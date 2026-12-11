# Discover

```text
POST /v1/discover
```

Search the catalog by describing the job in plain language. Free, public (no key required), and it never executes a paid call. One ranked list covers both tiers: routed **capabilities** and [raw provider endpoints](/docs/api/endpoints). `GET /v1/catalog/search?q=` runs the same search as a GET, without filters, and returns up to 20 items.

## Request

```json
{"query": "google serp", "limit": 10}
```

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `query` | string | yes | plain-language description of the job; short noun phrases work best |
| `limit` | integer | no | 1–50, default 10 |
| `kind` | string | no | `capability` or `endpoint`; both when omitted |
| `provider` | string | no | restrict to one provider's capabilities and endpoints |

A `kind` other than those two answers `400 invalid_request`; an unknown `provider` answers `409 provider_not_available`.

## Response

```json
{
  "items": [
    {
      "kind": "capability",
      "capability": "seo.serp",
      "title": "Live SERP results",
      "description": "Live Google or Bing results for a keyword and location, with SERP features and AI Overview presence.",
      "status": "live",
      "providers": ["dataforseo", "apify"],
      "live_providers": ["dataforseo", "apify"],
      "platforms": ["bing", "google"],
      "starting_price": {"amount": "0", "currency": "USD"},
      "health": {"status": "healthy", "latency_ms_p50": 4500},
      "score": 1.0,
      "hint": "routergrowth inspect -c seo.serp"
    },
    {
      "kind": "endpoint",
      "provider": "dataforseo",
      "endpoint": "/v3/serp/google/organic/live/advanced",
      "method": "POST",
      "title": "Serp: Google Organic Live Advanced",
      "description": "Live SERP provides real-time data on top search engine results for the specified keyword, search engine, and location. ...",
      "tags": ["google", "organic", "serp"],
      "status": "live",
      "cost": {"model": "per_task", "estimate": "0.0039", "per_result": null, "currency": "USD",
               "note": "the provider reports the exact cost of every task; that measured cost settles", "source": "provisional"},
      "health": {"status": "stable", "latency_ms_p50": 5800},
      "wrapped_by": ["seo.serp", "web.search"],
      "source": "openapi",
      "synced_at": "2026-10-08T08:21:23+00:00",
      "score": 0.93,
      "hint": "routergrowth inspect -p dataforseo -e /v3/serp/google/organic/live/advanced"
    }
  ],
  "hints": [
    "dataforseo /v3/serp/google/organic/live/advanced is wrapped by seo.serp, web.search: normalized output, a quote before the run, failover. Prefer the capability unless you need the raw fields.",
    "Raw endpoints return the provider's own payload and settle after the run on the provider's measured cost, never above your max_cost. inspect one before running it."
  ]
}
```

Prices on this page are catalog prices, which start at the Scale plan rate; [inspect](/docs/api/inspect) returns your workspace's exact price.

| Field | Notes |
| --- | --- |
| `kind` | `capability` or `endpoint` |
| `status` | capabilities: `live`, or `coming_soon` (no live provider yet: a run answers `provider_not_available`). Endpoints: `live`, or `ready` (listed, but the provider's account is not open, so it cannot run today) |
| `live_providers` | providers with a real adapter and an active account, routable now |
| `starting_price` | the cheapest offer that can run now (a planned provider's rate card counts only while nobody serves the capability) |
| `cost` | endpoints only: the cost `model` (`per_task`, `per_request`, `per_event`, `credits`, `compute`, `free` or `unknown`), the rate-card `estimate` and `per_result` where the provider publishes them, and a `note` on how the charge settles |
| `health` | the verdict (`healthy`, `stable`, `degraded`, `outage` or `unknown`) with the typical (p50) latency in milliseconds; for a capability, its first live provider's |
| `wrapped_by` | endpoints only: capabilities whose live adapter calls this endpoint |
| `source`, `synced_at` | endpoints only: where the endpoint was imported from (`openapi`, `store` for the Apify store, `manual` for a hand-maintained manifest) and when it was last synced |
| `score` | relevance, normalized to the top hit |
| `hint` | the CLI command to inspect the item |
| `hints` | top-level: what to do next (which capability wraps an endpoint, how raw calls bill, what to try when nothing matched) |

Ranking is BM25 over names, titles, descriptions, tags and providers with synonym and prefix expansion. Capabilities outrank endpoints on equal relevance, live outranks not-yet-live, and a live capability that wraps an endpoint always ranks above it. An empty `items` array means nothing matches: the `hints` say what to try; the [catalog](/catalog) and each provider's endpoint list (`GET /v1/catalog/providers/{provider}/endpoints`) are the full inventories.

Discover allows 60 requests a minute per key, or per IP address without one ([rate limits](/docs/api/overview#rate-limits)).

## Next

[Inspect](/docs/api/inspect) the winning candidate before running it.
