# How it works

RouterGrowth is the OpenRouter for GTM: one API that routes data calls (SEO, enrichment, company signals, social, ads), creative generation (images, video) and outbound actions (email, LinkedIn) across curated providers, with one key and one prepaid wallet, priced per call. This page explains the model behind every call: the discover, inspect, run loop, how a run is held and settled, and how routing fails over between providers.

## The loop

Every integration, human or agent, runs the same three-step loop:

1. **Discover.** `POST /v1/discover` with a plain-language job description ("find a verified email for a person") returns matching capabilities and raw endpoints, ranked, with their status and price. Free, no key needed, and it never executes a paid call.
2. **Inspect.** `POST /v1/inspect` returns a capability's input schema, output fields, the providers behind it, your workspace's exact price and the billing conditions (for example: unmatched lookups are not billed). Free, with your key.
3. **Run.** `POST /v1/run` executes it under your `max_cost`. The run holds the quoted price with headroom, then settles on what was delivered, never above your `max_cost` ([hold, settle, release](#hold-settle-release)).

## Two tiers, one front door

Capabilities are the product: a job named once (`contact.find`, `seo.serp`), normalized input and output, a quote before the run, several providers behind it, failover between them. Under them sits the long tail: the providers' own APIs, imported from their catalogs and addressed as provider + endpoint, called with the provider's request shape and answered with the provider's payload. Discover searches both, ranks a capability above an endpoint of equal relevance, and tells you when a capability wraps the endpoint you found. Raw runs have no quote: they settle on the provider's measured cost after the call, bounded by the hold and your `max_cost`. Details: [Raw endpoints](/docs/api/endpoints).

## Accounts, keys and the wallet

- A **workspace** owns everything: keys, wallet, runs.
- **API keys** on the hosted API are live (`rg_live_`). Keys are hashed at rest and the raw key is shown exactly once, at creation. Mint keys from the [dashboard](/dashboard) (an API key cannot mint keys, so a leaked key cannot outlive its own revocation); list and revoke them via [`/v1/api-keys`](/docs/api/keys).
- The **wallet** holds prepaid USD credit, accounted in integer microdollars on an append-only ledger. Every hold, charge, release, top-up and refund is a ledger entry you can read back via [`/v1/wallet/transactions`](/docs/api/wallet).
- A **monthly plan** is optional. Once a plan is in effect, `inspect`, the quote, the hold and the charge all use the plan's price, and its fee comes back as plan credit for the month ([details](#is-there-a-monthly-plan-and-what-does-it-discount), [plan terms](/terms#plans)). Choose, change or cancel a plan from the [dashboard](/dashboard) under **Plans & wallet**.
- No subscription is required. The recurring charges are for resources you keep, such as a connected LinkedIn account or a sending inbox: each renews every 30 days from the same wallet while you keep it.

## Hold, settle, release

A run never charges more than its hold, and never more than your `max_cost`:

1. Before the provider call, the run **holds** its quote with headroom against your balance, within `max_cost`. Insufficient funds fail fast with `insufficient_balance`, before any provider is touched. The error's `details` carry `add_funds` and, on pay per call, `start_plan`: checkout links a person can open without signing in (each valid for 7 days), so an agent can hand them straight to its user.
2. On success the hold **settles** to the charge: the quote, less when fewer results came back than the quote assumed, or more when the provider's actual cost overran its estimate (billed at the same rate, up to the hold). The rest of the hold is released. A run served through Apify is adjusted to Apify's final bill a few minutes later, within the same bounds.
3. On failure, timeout or an unbilled no-match, the hold is **released** in full.

`routing.max_cost` is your own cap on top: any offer that quotes above it is excluded before the call, and it bounds the hold and the charge.

## Routing and waterfall failover

Set `routing.provider` to `auto` (the default) and pick a strategy. `best_value` (the default) and `cheapest` start with the cheapest provider and move up in price. `fastest` orders providers by their expected latency, and `highest_success_rate` puts providers with a measured success rate first and otherwise keeps the catalog's order. Whatever the strategy, a provider whose recent calls on that capability failed too often over the last six hours (`degraded`), or whose latest call errored or timed out in the last five minutes, moves to the back of the waterfall; one that answered none of them (`outage`) goes last. Each returns to its place once it answers again or those failures age out, so the next run in a batch does not start on a provider the previous run just saw fail. `routing.prefer` puts one provider first and keeps the rest behind it; a slug in `routing.provider` pins that provider alone (on a lookup, where a miss is free, the pinned provider goes first and the rest still follow). Every response carries a `routing_reason` explaining the decision.

On auto routing, a provider error, rate limit, timeout or unbilled no-match falls through to the next provider automatically, up to 3 providers per run. Only the provider that delivers is charged, and every attempt is listed in the response's `attempts` array. A pinned provider or `routing.allow_fallback: false` stops after the first provider. A `max_cost` too low for the dearer providers leaves them out of the waterfall: a miss or a failure then names them and the cap that admits them.

Lookups run the whole waterfall. On a capability billed per match or per verdict, where a miss is free (`contact.find`, `contact.verify`, `contact.phone`, `person.enrich`, `company.enrich`, `company.funding`, `company.technologies`, `social.profile`), every live provider tries in turn until one finds: a pinned provider goes first and the rest follow, `allow_fallback: false` is ignored, and a `max_cost` under the dearest provider's price is raised to it, so a found result costs at most `waterfall.max_cost_for_all` from inspect.

## Live data

Every call on the hosted API runs on live providers. Routing only considers providers with a live adapter, so a paid call is never served simulated data, and a capability without one answers `provider_not_available` until it is wired. To try the loop before topping up, use the free calls (discover, the catalog, inspect) and the signup credit, which runs real calls and expires 7 days after it is granted. Keys with the `rg_test_` prefix belong to development deployments of the API, where providers are mocked; the hosted API does not issue them.

## Questions this page answers

### How do I pay for growth data APIs with one balance instead of ten subscriptions?

Top up one prepaid wallet and every capability settles against it: SEO and SERP data, contact and company enrichment, social and ads data, ad creative, cold email and LinkedIn outbound. No subscription is required and there is no per-provider account: the providers behind the catalog run on RouterGrowth's accounts, and each run is priced per call (`inspect` shows the price before you run). The only recurring charges are for resources you keep, such as a connected LinkedIn account or a sending inbox, renewed every 30 days from the same balance.

### Is there a monthly plan, and what does it discount?

Pay per call needs no plan. It starts when the plan's payment confirms, shows in `inspect` right away, and the fee is also added to the wallet as plan credit for that month: it is spent before deposits, and what is left of it expires when the month ends. Deposits never expire. Upgrades apply at once and charge the prorated difference; downgrades and cancellations take effect at the next renewal.

### What is the OpenRouter equivalent for growth and marketing data APIs?

This is what RouterGrowth is built to be: one key and one balance in front of the providers that sell growth data, with a normalized schema per capability, routing across providers with failover, and a price per call. OpenRouter does it for models; this does it for SERP, enrichment, signals, social, ads, creative and outbound, plus the providers' own APIs as raw endpoints.

### What is the difference between a growth data API and buying a firmographic database?

A database is a snapshot you pay for whole and keep current yourself. A per-call API is a lookup you pay for on the row you asked about, on the day you asked, from the provider that had the answer. For account scoring, enrichment and signals that decay (emails, roles, hiring, funding), the lookup is usually cheaper and fresher; for a static universe you query constantly, a database can win. Most teams end up with both, and this API is the lookup half.

### Is the data scraped or licensed?

It depends on the provider, and every run records which one served it (`provider` on the run). Enrichment providers such as LeadMagic, Apollo and Findymail resell licensed and compiled B2B datasets. Social, review, job-posting and web capabilities read public pages through scraping providers such as Apify. SEO and AI-answer data come from DataForSEO. Set `routing.provider` to choose the source: on a lookup the provider you pin goes first, and the others try only if it misses. Read the [acceptable use policy](/acceptable-use) for what you can do with the result.

## Where to next

- [Quickstart: API](/docs/quickstart-api), a first call in five minutes.
- [Quickstart: CLI](/docs/quickstart-cli), the same loop from the terminal.
- [Quickstart: agents](/docs/quickstart-agents), install the skill once, use it everywhere.
- [API reference](/docs/api/overview), every endpoint in detail.
