# Inspect

```text
POST /v1/inspect
```

The contract for one capability: input schema, output fields, the providers behind it, your workspace's exact prices, billing conditions and health. Free, with a key. Inspect before the first run of a capability: its input schema is the source of truth, and its offers are what the run will be priced at. Without a key, `GET /v1/catalog/capabilities/{capability}` returns the same contract at catalog prices.

## Request

```json
{"capability": "contact.find"}
```

Unknown capabilities return `capability_not_found` (404). For a [raw endpoint](/docs/api/endpoints), pass the provider and the endpoint instead:

```json
{"provider": "dataforseo", "endpoint": "/v3/serp/google/organic/live/advanced"}
```

That returns the provider's own contract (`input` with `pathParams`, `queryParams`, `body`, `bodyType`; `example`; `cost`; `billing`, with the hold for the example input and how the call settles; `health`; `wrapped_by`; a ready `run.cli` and `run.http`; `hints`). Unknown endpoints return `endpoint_not_found` (404), an unknown provider `provider_not_available` (409).

## Response

Abridged, for a workspace on the Scale plan. Prices on this page are catalog prices, which start at the Scale plan rate; `inspect` returns your workspace's exact price.

```json
{
  "capability": "contact.find",
  "title": "Find & verify work email",
  "category": "enrichment",
  "status": "live",
  "simulated": false,
  "description": "Find a professional email from a person and company.",
  "input_schema": {
    "type": "object",
    "required": ["first_name", "last_name", "company_domain"],
    "properties": {"first_name": {"type": "string"}, "last_name": {"type": "string"}, "company_domain": {"type": "string"}}
  },
  "output_fields": ["email", "status", "employment_verified", "mx_provider", "person", "company"],
  "billing": {"unit": "per_match", "bill_on_no_match": false, "note": "Charged only when a valid email is found; a miss is free. ..."},
  "providers": ["leadmagic", "apollo", "tomba", "icypeas", "hunter", "findymail", "peopledatalabs"],
  "live_providers": ["leadmagic", "apollo", "icypeas", "findymail"],
  "platforms": [],
  "offers": [
    {
      "provider": "icypeas",
      "mode": "platform_prepaid",
      "provider_status": "live",
      "executable": true,
      "wired": true,
      "verified": true,
      "platforms": [],
      "verified_platforms": ["*"],
      "price": {"amount": "0", "currency": "USD", "note": "measured margin over provider cost"},
      "health": {"status": "healthy", "latency_ms_p50": 6400},
      "pricing": {"currency": "USD", "base": "0.013884", "per_result": "0", "default_limit": null}
    }
  ],
  "starting_price": {"amount": "0", "currency": "USD"},
  "waterfall": {
    "providers": ["icypeas", "apollo", "leadmagic", "findymail"],
    "max_cost_for_all": {"amount": "0", "currency": "USD"},
    "runs_every_provider": true,
    "note": "A miss is not charged: with max_cost at max_cost_for_all, each provider in turn tries until one finds, and you pay that one provider's price only when it finds. ..."
  },
  "hints": ["Use provider=\"auto\" for capabilities unless you deliberately need one provider. ..."]
}
```

`status` is `live`, or `coming_soon` while no live provider serves the capability (a run then answers `provider_not_available`).

`simulated` says where a run of the capability executes: `false` on the hosted API, always, where every run calls real providers and returns real data. It is `true` only on a development deployment, which serves labeled mock data. The same field is on every [run receipt](/docs/api/run#response). `sandbox` is the old name for it, kept for older clients with the same value. Neither says anything about your account, a connected sender or the price.

`waterfall` lists the providers a default run tries, in order, and `max_cost_for_all`: the `max_cost` that lets every one of them try a call at the default input (the default `limit` on a metered capability). Set `max_cost` from it. Where the price depends on the platform, `max_cost_for_all.by_platform` gives each platform's cap and `amount` covers the dearest. A larger `limit` quotes more. `runs_every_provider` is `true` on a lookup: every live provider tries, a pinned provider goes first, and a lower `max_cost` is raised to `max_cost_for_all` ([waterfall failover](/docs/api/run#waterfall-failover)). `note` says the same in words. `skipped`, when present, lists the providers left out of `providers` right now, each as `{provider, reason}`: a provider that has used the month's platform credits is not tried until the next cycle, and a run's receipt carries the same list ([response](/docs/api/run#response)). `waterfall` is `null` when nothing can route the capability.

`hints` gives free guidance on routing the capability, and on `people.search`, on building the list.

## Offers

Each entry in `offers` is one provider's version of the capability:

| Field | Notes |
| --- | --- |
| `provider` | provider slug |
| `mode` | `platform_prepaid`: the call runs on RouterGrowth's account with the provider and is billed to your wallet |
| `provider_status` | `live` (adapter and account), `ready` (adapter built, account pending), or `sandbox` and `planned` (no adapter yet) |
| `executable` | whether routing will consider it right now; `false` on a live provider that has used the month's platform credits |
| `unavailable_reason` | present only while a live provider is left out of routing: why, and until when ("apollo has used this month's platform credits; it is skipped until the next cycle.") |
| `wired` | a real adapter exists for this provider and capability |
| `platforms` | platforms this offer covers (for social and ads capabilities) |
| `price` | `{amount, currency, note}`: the price for one result (on the cheapest platform, where it varies); the note says how the price was set and how a call is quoted |
| `pricing` | on wired offers: `base`, `per_result` and `default_limit`, or `by_platform` with each platform's `base`, `per_result` and any `minimum`; a call is quoted as `base + per_result x limit`, never under the minimum |
| `health` | the verdict (`healthy`, `stable`, `degraded`, `outage` or `unknown`) and `latency_ms_p50`, the typical latency in milliseconds |

Called with a key, the prices are your workspace's own, after any plan or negotiated rate, and a run's quote, hold and `max_cost` check use the same numbers. `discover`, the catalog endpoints and the [catalog](/catalog) pages show catalog prices, at the Scale plan rate; on another plan or on pay per call, a call costs more.

## Billing conditions

`billing` states when a call is charged: its `unit` (`per_call`, `per_match`, `per_verdict`, `per_result`, `per_search` and so on), whether a no-match is billed (`bill_on_no_match`), and a `note`. Some capabilities bill per call, some only on a match, metered ones base plus per result. The prices in `billing.note` are in the same terms as the offers beside them: your workspace's own with a key, the Scale plan's without one.

Recurring charges are stated there too. On `linkedin.account`, `instagram.account` and `whatsapp.account` (a Gmail account has no monthly fee), `billing.note` gives what each connected account costs your workspace every 30 days; that is the figure to show a user before connecting one, and the figure the renewal charges. The same amount is `seat_price` on the `GET /v1/<network>/accounts` listing. A [run](/docs/api/run) follows these conditions: an unbilled no-match releases the hold and, on auto routing, falls through to the next provider.
