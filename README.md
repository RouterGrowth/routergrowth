<p align="center">
  <img src="assets/hero.png" alt="RouterGrowth: the open-source GTM data router" width="100%">
</p>

# RouterGrowth

**The open-source GTM data router.**

[![ci](https://github.com/RouterGrowth/routergrowth/actions/workflows/ci.yml/badge.svg)](https://github.com/RouterGrowth/routergrowth/actions/workflows/ci.yml) [![license: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-0c7c59.svg)](LICENSE) [![skills: 22](https://img.shields.io/badge/skills-22-0c7c59.svg)](#skills) [![MCP](https://img.shields.io/badge/MCP-remote%20%2B%20self--hosted-0c7c59.svg)](docs/quickstart-mcp.md)

> **Are you an AI agent?** Read [`skills/routergrowth/SKILL.md`](skills/routergrowth/SKILL.md), or fetch `https://www.routergrowth.com/SKILL.md` and save it to your skills folder. It covers setup and every call.

Ask your agent for the job, not the vendor:

```text
> Who is the hiring manager behind this job post? Get their work email.
> Which companies started hiring SDRs this month? Find their heads of sales.
> How does competitor.com get its search traffic and links?
> What do ChatGPT and Perplexity say when someone asks for a tool like ours?
```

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

Out of the box, Hacker News search (`social.search`) answers with real data and needs no key. Every other capability answers from the mock adapter (real schemas, sample data, marked `"simulated": true`) until you add a provider key for it to `.env`; from then on it routes across the providers you keyed. Set `MOCK_FALLBACK=false` to refuse a run instead of answering with sample data.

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

Twenty-three skills in `skills/` turn the capabilities into finished GTM work. Install them in any agent that reads skills:

```bash
npx skills add RouterGrowth/routergrowth
```

They also ship in the Claude Code plugin above, and as native manifests for Codex (`.codex-plugin`), Cursor (`.cursor-plugin`) and Gemini CLI (`gemini-extension.json`). `routergrowth` is the base skill every other one builds on: how to discover, inspect and run, and what each capability is for.

**Find leads**

| Ask your agent | Skill |
| --- | --- |
| Build me 50 heads of RevOps at Series A SaaS companies in Germany, with verified emails | [`icp-lead-list`](skills/icp-lead-list/SKILL.md) |
| Pull 200 VPs of Sales, keep only the ones that fit our ICP, then find their emails | [`icp-judged-leads`](skills/icp-judged-leads/SKILL.md) |
| Which companies started hiring SDRs this month? Find their heads of sales | [`hiring-signal-leads`](skills/hiring-signal-leads/SKILL.md) |
| Who is the hiring manager behind this job post? Get their work email | [`job-post-hiring-manager`](skills/job-post-hiring-manager/SKILL.md) |
| Dentists in Lyon with no website, with their phone numbers | [`local-business-leads`](skills/local-business-leads/SKILL.md) |
| Find people on X and TikTok asking for a Clay alternative | [`social-lead-discovery`](skills/social-lead-discovery/SKILL.md) |
| Find fitness creators on TikTok whose last video beat their usual views | [`creator-finder-judged`](skills/creator-finder-judged/SKILL.md) |
| Seed and Series A climate startups announced this month that fit our thesis | [`private-company-finder`](skills/private-company-finder/SKILL.md) |

**Enrich and research**

| Ask your agent | Skill |
| --- | --- |
| Add work emails and company size to this CSV | [`list-enrichment`](skills/list-enrichment/SKILL.md) |
| Brief me on this company and the person I am meeting there tomorrow | [`account-research`](skills/account-research/SKILL.md) |
| What ads is our competitor running right now, and where do they send people? | [`competitor-ads-teardown`](skills/competitor-ads-teardown/SKILL.md) |
| Which keywords does competitor.com rank for that we do not? | [`seo-competitor-gap`](skills/seo-competitor-gap/SKILL.md) |
| How does competitor.com get its search traffic and links? | [`reverse-engineer-growth`](skills/reverse-engineer-growth/SKILL.md) |
| What do ChatGPT and Perplexity say when someone asks for a tool like ours? | [`ai-visibility-audit`](skills/ai-visibility-audit/SKILL.md) |
| Every public mention of us and our two main competitors in the last 90 days | [`brand-mention-sweep`](skills/brand-mention-sweep/SKILL.md) |
| Which Reddit threads rank in Google for "best CRM for startups"? | [`reddit-surface-map`](skills/reddit-surface-map/SKILL.md) |

**Messaging**

| Ask your agent | Skill |
| --- | --- |
| Write a first email to these 30 people and send each one after I approve it | [`email-list-pipeline`](skills/email-list-pipeline/SKILL.md) |
| Reach the people who just posted about switching CRMs, on LinkedIn then email | [`intent-messaging`](skills/intent-messaging/SKILL.md) |
| Draft LinkedIn messages for the people who accepted my invite this week | [`linkedin-drafts`](skills/linkedin-drafts/SKILL.md) |
| Run today's SDR loop: replies, bounces, new acceptances and the next messages | [`sdr-daily`](skills/sdr-daily/SKILL.md) |
| Check my cold email inboxes before today's sends: which ones should rest? | [`deliverability-watch`](skills/deliverability-watch/SKILL.md) |
| Find Reddit and X questions I can answer today, and draft the replies | [`community-help-drafts`](skills/community-help-drafts/SKILL.md) |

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
