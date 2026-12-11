# RouterGrowth

**The open-source GTM data router.**

One API, one MCP server and one CLI in front of the data providers a go-to-market agent needs: work emails, lead lists, company and people enrichment, SEO and AI answer visibility, social posts and profiles, ad libraries, local businesses, news, and outbound on email and LinkedIn. Your agent asks for a capability (`contact.find`, `people.search`, `seo.serp`), the router picks the provider, falls back to the next one when the first misses, and returns one normalized answer with a receipt.

This repository is the router that runs [routergrowth.com](https://www.routergrowth.com), plus the skills, plugins and CLI that agents use to call it. Run it yourself with your own provider keys, or use the hosted service and skip the keys.

```
your agent ──> discover ──> inspect ──> run ──> provider A ──miss──> provider B ──> one answer + receipt
```

## Why a router

Every GTM data provider covers a slice. One finds the email, another verifies it, a third has the phone number, and each has its own API, auth, payload and pricing. An agent that calls them directly has to learn all of that, and it pays for every miss.

The router keeps that knowledge in one place:

- **Capabilities, not vendors.** The agent asks for `contact.find`. The catalog says which providers can serve it and in what order.
- **Waterfalls.** When a provider misses, the next one tries, until one answers or the list runs out.
- **A contract before the run.** `inspect` returns the input schema, the output fields and the waterfall, so the agent knows what to send and what comes back.
- **One shape out.** Every provider's answer comes back in the capability's schema, with the provider named on the receipt.
- **Raw endpoints too.** When a capability does not fit, the provider's own endpoint is one call away (`kind: endpoint` in discover).

## Quickstart

### Hosted

Nothing to run. Install the plugin in Claude Code:

```bash
claude plugin marketplace add RouterGrowth/routergrowth
```

```bash
claude plugin install routergrowth@routergrowth
```

Then run `/mcp` and approve a workspace. Other agents add the remote MCP server `https://api.routergrowth.com/mcp/claude` (OAuth). Per-agent steps are in [docs/quickstart-mcp.md](docs/quickstart-mcp.md).

### Self-hosted

With Docker:

```bash
cp .env.example .env
```

```bash
docker compose up -d
```

```bash
docker compose exec router python -m app.selfhost init --email you@company.com --org "Acme"
```

Or with Python 3.12:

```bash
pip install -r requirements.txt
```

```bash
cp .env.example .env
```

```bash
python -m app.selfhost init --email you@company.com --org "Acme"
```

```bash
uvicorn app.main:app --port 8000
```

`init` prints a live API key once. Try it:

```bash
curl -s localhost:8000/v1/discover -H "Authorization: Bearer $ROUTERGROWTH_API_KEY" -H "Content-Type: application/json" -d '{"query": "find a work email"}'
```

Out of the box every capability answers from the mock adapter: real schemas, made-up data, no network. Set `ENABLE_LIVE_PROVIDERS=true` and add the provider keys you have to `.env`; each capability then routes across the providers you keyed and skips the others.

Point your agent at your own server:

```bash
claude mcp add --transport http routergrowth http://localhost:8000/mcp/claude --header "Authorization: Bearer $ROUTERGROWTH_API_KEY"
```

## Prices

There are none in this repository. Every call quotes $0 and nothing is charged: your providers bill their own accounts, on your keys, at your rates, so set spend limits in each provider's own dashboard. The `max_cost` field still exists in the API and the MCP tools, for compatibility with the hosted service, but in a self-hosted router it bounds nothing.

Without prices, a waterfall starts in the catalog's order, which is the order the hosted service tries providers in before it has measured anything. Once your router has results of its own, it ranks providers by measured success and speed.

The hosted service at [routergrowth.com](https://www.routergrowth.com) adds its prices, one balance across every provider and its own provider keys.

## How a call works

1. **discover** a capability from plain words: `{"query": "verify an email"}` returns the closest capabilities and raw endpoints.
2. **inspect** it: the input schema, the output fields and the providers in its waterfall.
3. **run** it. The router tries the providers in order and stops at the first answer.
4. Read the **receipt**: which providers tried, which one answered and why the others did not. Long runs return a `run_id` you can poll or receive by webhook.

The same four steps are MCP tools (`discover`, `inspect`, `run`, `batch_run`) and CLI commands (`routergrowth discover`, `inspect`, `run`, `batch`). For anything you ask again, `watch` keys every record on the first call and returns only what changed after that.

## What it routes

Capability families in the catalog (`app/catalog/seed.py`):

| Family | Examples |
| --- | --- |
| Contacts | `contact.find`, `contact.verify`, `contact.phone`, `person.enrich` |
| Lead lists | `people.search`, `company.search`, `investor.people` |
| Companies | `company.enrich`, `company.technologies`, `company.jobs`, `funding.rounds`, `news.search` |
| SEO and AI answers | `seo.serp`, `seo.keywords`, `seo.backlinks`, `seo.competitors`, `aeo.*` |
| Social | `social.search`, `social.profile`, `social.posts`, `social.comments` |
| Ads | `ads.search`, `ads.creatives`, `ads.landing_pages` from the public ad libraries |
| Local | `local.places`, `reviews.search` |
| Web | `web.search`, `web.scrape`, `domain.*` |
| Outbound | `email.send`, `linkedin.invite`, `linkedin.message`, `whatsapp.*`, `gmail.*` |
| Work apps | `hubspot.*`, `salesforce.*`, `slack.*`, `jira.*`, `searchconsole.*`, `googleanalytics.*` |

Each provider is one module in `app/adapters/`. The catalog lists the providers and their order per capability; an adapter turns the provider's payload into the capability's schema.

## Skills

Twenty-two skills in `skills/` turn the capabilities into finished GTM work. They ship in the Claude Code plugin, and as native manifests for Codex (`.codex-plugin`), Cursor (`.cursor-plugin`) and Gemini CLI (`gemini-extension.json`). Any agent that reads skills can add them with `npx skills add RouterGrowth/routergrowth`.

| Skill | What it does |
| --- | --- |
| `routergrowth` | The base skill: how to discover, inspect and run, and what each capability is for |
| `icp-lead-list` | An ideal customer profile in, a scored lead list with verified emails out |
| `icp-judged-leads` | A people search where every row is judged against your ICP before any email is paid for |
| `job-post-hiring-manager` | One job posting in, the person who owns the role out, with a verified work email |
| `private-company-finder` | Private companies that match an investment thesis, judged one by one |
| `creator-finder-judged` | TikTok and Instagram creators whose recent video beat their usual views, judged before any contact lookup |
| `hiring-signal-leads` | Companies hiring for the role you sell to, their buyers and a first email for each |
| `local-business-leads` | Local businesses from Google Maps, filtered, with contacts |
| `list-enrichment` | Your CSV or pasted list, enriched with work emails and company data |
| `account-research` | A one-page brief on a company and the person you are meeting |
| `email-list-pipeline` | A verified contact list and personalised emails for people you have a reason to write to |
| `intent-messaging` | A multichannel sequence for people showing a dated public intent signal |
| `linkedin-drafts` | LinkedIn messages you send yourself, to people with a reason to hear from you |
| `sdr-daily` | One day of an SDR loop: replies, bounces, acceptances and the next messages |
| `social-lead-discovery` | Leads from posts and comments on X, Instagram, TikTok and YouTube |
| `competitor-ads-teardown` | The ads competitors run now, their landing pages and what they say |
| `seo-competitor-gap` | The search traffic competitors win and you do not |
| `reverse-engineer-growth` | How a company gets its search traffic and links, with every page and backlink labelled |
| `ai-visibility-audit` | What ChatGPT, Claude, Gemini and Perplexity say about your brand and category |
| `brand-mention-sweep` | Every public mention of a brand and its competitors over the last 90 days |
| `reddit-surface-map` | The Reddit threads and subreddits that own your category |
| `community-help-drafts` | Reddit and X questions you can answer, with a draft reply you post yourself |

No skill sends, posts or buys without the user's approval in the conversation.

## CLI

`cli/` is a dependency-free Node CLI (Node 18 or later):

```bash
node cli/bin/routergrowth.js discover -q "find a verified email"
```

It reads `ROUTERGROWTH_API_KEY` and `ROUTERGROWTH_API_URL` (set the second to `http://localhost:8000` for your own server). Commands: `discover`, `endpoints`, `inspect`, `run`, `batch`, `runs`, `history`, `events`, `watch`, `watches`, `tables`, `rows`, `balance`, `transactions`, `keys`, `whoami`. Full reference: [docs/quickstart-cli.md](docs/quickstart-cli.md).

## Repository map

| Path | What is there |
| --- | --- |
| `app/main.py` | The FastAPI app: `/v1`, `/mcp`, `/oauth`, `/healthz`, `/api-reference` |
| `app/api/v1.py` | The REST API |
| `app/mcp.py` | The MCP server and its tools |
| `app/oauth.py` | OAuth for MCP clients |
| `app/catalog/seed.py` | Capabilities, providers and waterfall order |
| `app/discover.py` | Plain-words search over capabilities and endpoints |
| `app/routing.py` | Which providers may serve a call, and in what order |
| `app/executor.py` | The run state machine: try providers in order, record the receipt |
| `app/adapters/` | One module per provider, plus `mock.py` |
| `app/billing.py` | Workspace wallets (unused when `UNLIMITED_ORG_IDS=*`) |
| `app/watch.py`, `app/webhooks.py`, `app/events.py` | Watches, webhooks and the event feed |
| `app/selfhost.py` | `init`: first user, workspace and key |
| `migrations/` | Alembic migrations (Postgres or SQLite) |
| `docs/` | The documentation, as markdown |
| `skills/` | Agent skills |
| `cli/` | The CLI |
| `tests/` | The test suite |

## Configuration

Every setting is an environment variable named after a field in `app/config.py`. The ones that matter for self-hosting are in [.env.example](.env.example):

| Variable | Default | What it does |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./routergrowth.db` | SQLite for one machine, Postgres for more |
| `API_KEY_HASH_SECRET` | a development value | Hashes API keys. Set your own before you mint keys you keep |
| `UNLIMITED_ORG_IDS` | empty | `*` runs every workspace without a wallet |
| `ENABLE_LIVE_PROVIDERS` | `false` | Off: mock answers. On: real providers, for the keys you set |
| `PUBLIC_API_URL` | `http://localhost:8000` | The address agents reach the server on |

## Contributing

Issues and pull requests are welcome. Adding a provider is the most useful contribution: an adapter in `app/adapters/`, its offers in `app/catalog/seed.py` and a test with a recorded response. See [CONTRIBUTING.md](CONTRIBUTING.md). If you run the API yourself and want it listed, read [PROVIDERS.md](PROVIDERS.md). Security reports go to the address in [SECURITY.md](SECURITY.md), not to issues.

## License

The router is licensed under the [Apache License 2.0](LICENSE): run it, change it, host it and build on it, for yourself or for others. The skills and the CLI are under the MIT License. "RouterGrowth" and the logo are trademarks of Altria LLC, so a fork you host needs its own name (see [NOTICE](NOTICE)).
