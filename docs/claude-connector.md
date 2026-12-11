# Claude connector

The RouterGrowth connector for Claude gives claude.ai, Claude Desktop and the Claude mobile apps company and contact research, search and SEO data, AI answer visibility, social research, your connected email, LinkedIn, Instagram, WhatsApp and Gmail accounts, and workspace lists. Each tool does one thing, says what it costs, and debits one prepaid RouterGrowth balance.

```text
https://api.routergrowth.com/mcp/claude
```

This is the server RouterGrowth built for the Claude Connectors Directory. It differs from the general [MCP server](/docs/quickstart-mcp) at `/mcp` in four ways: one tool per operation instead of a discover, inspect, run loop; a fixed list of operations, so LinkedIn comments and the recent funding rounds feed are on `/mcp` only; no AI image, video or audio generation and no domain purchase; no raw provider endpoints. Agents and coding tools that want the full catalog keep using `/mcp`.

## What it is for

Sales, marketing and founder work that needs outside data inside a Claude conversation:

- **Account research:** what a company does, its size, funding, technology stack and open roles, before a meeting or an outreach.
- **Lead lists:** people at given companies or matching titles and locations, with verified work emails found only for the people you keep.
- **Search and SEO:** live Google and Bing results, keyword volumes, backlinks, a domain's organic footprint and its competitors.
- **AI visibility:** what ChatGPT, Claude, Gemini or Perplexity answer to a buyer question, and which sources they cite.
- **Social and local research:** public profiles, posts and comments, Google Maps places and reviews, public ad libraries.
- **Conversations from your own accounts:** email from a RouterGrowth inbox or your Gmail, LinkedIn, Instagram and WhatsApp messages to people who expect to hear from you, with replies read back in the same chat. Send tools are marked destructive so Claude can ask before each one, and [acceptable use](/acceptable-use) rules out unsolicited bulk messaging.
- **Lists that last:** workspace tables keep a list between conversations, and the do-not-contact list blocks sends to anyone on it.

## Connect it

1. In claude.ai, open **Customize → Connectors**, find **RouterGrowth** in the directory and select **Connect**. If it is not listed in your directory yet, select **Add custom connector** and paste the URL above. If the dialog asks how people connect, choose **Sign in now**, and **Register automatically** for the OAuth client: RouterGrowth registers each client dynamically.
2. Sign in on the RouterGrowth page (password, Google, GitHub or an emailed code). 
3. Approve the workspace whose balance the connector should use.
4. In a chat, select **+**, then **Connectors**, turn RouterGrowth on and ask: "What is my RouterGrowth balance?" That call is free.

A connector added on claude.ai also appears in Claude Desktop and the mobile apps. On Team and Enterprise plans an Owner enables the connector for the organization first; each member then connects with their own RouterGrowth account.

## How it works

- **Sign-in:** OAuth 2.1 with PKCE. Approving grants one scope, `mcp`: the tools and the balance of the workspace you picked. The connector cannot mint API keys, change billing or invite members. Access tokens last 24 hours and Claude refreshes them on its own; a connection left unused for 90 days has to sign in again.
- **One balance:** every paid tool debits the prepaid balance of the connected workspace. Add credit or set auto top-up on the [dashboard](/dashboard). Without credit, paid tools return an error and spend nothing; the free tools keep working.
- **A cap on every paid call:** paid tools take `max_cost` in USD. Providers priced above it are skipped, and a call no provider can serve within it is refused before anything runs. `get_operation_pricing`, free, returns a tool's current price and `waterfall.max_cost_for_all`, the cap that lets every provider try. On lookups (an email, a phone number, a verification, a person, a company), a lower cap is raised to `max_cost_for_all` so every provider still tries; you pay one provider's price, and only for a result.
- **Pay for results:** most lookups are charged only when they find something (an email, a company, a profile); list tools are priced per row returned, some also per search. Each tool's description states its billing rule.
- **Receipts:** every paid call returns a run id, the provider used and the amount charged. `list_runs` and `get_run` read them back for free.
- **Long calls:** a call waits up to 25 seconds by default and 45 at most. A call still running comes back with its run id; `get_run` waits for the result without paying again.

## The tools

`tools/list` returns 102 tools when [workspace tables](/docs/api/tables) are on, and 90 when they are off. Prices on this page are catalog prices, which start at the Scale plan rate; `inspect` returns your workspace's exact price. In Claude, the free `get_operation_pricing` tool returns it.

| Group | Tools | Billing |
| --- | --- | --- |
| People and companies | `contact_find`, `contact_verify`, `contact_phone`, `person_enrich`, `people_search`, `company_enrich`, `company_search`, `company_technologies`, `company_jobs`, `company_funding` | paid; lookups only for a result (a verification for a valid or invalid verdict), lists per row returned, some also per search |
| Search, SEO and AI answers | `web_search`, `web_scrape`, `web_extract`, `news_search`, `seo_serp`, `seo_keywords`, `seo_backlinks`, `seo_domain_overview`, `seo_ranked_keywords`, `seo_competitors`, `seo_page_audit`, `aeo_answer`, `aeo_keywords`, `aeo_mentions` | paid, per search, page or answer; some also per row |
| Local, reviews and ads | `local_places`, `reviews_search`, `ads_search` | paid, per search (some routes also per place) or per review |
| Social | `social_profile`, `social_posts`, `social_search`, `social_comments` | paid, per profile found or per post or comment returned |
| Domains and email sending | `domain_search`, `domain_dns`, `email_domain`, `email_inboxes`, `create_email_inbox`, `rename_email_inbox`, `email_send`, `email_messages`, `email_warmup_start`, `email_warmup_pause`, `email_warmup_resume`, `email_warmup_stop`, `email_warmup_status` | listing, renaming and status free; domain searches, DNS changes and inbox reads per call; sending domains, inboxes and warm-up per 30 days; sends per email |
| LinkedIn | `linkedin_accounts`, `linkedin_account`, `linkedin_search`, `linkedin_profile`, `linkedin_invite`, `linkedin_invitations_sent`, `linkedin_message`, `linkedin_messages` | quoted by `inspect` |
| Instagram | `instagram_accounts`, `instagram_account`, `instagram_profile`, `instagram_message`, `instagram_messages` | quoted by `inspect` |
| WhatsApp | `whatsapp_accounts`, `whatsapp_account`, `whatsapp_profile`, `whatsapp_message`, `whatsapp_messages` | quoted by `inspect` |
| Gmail | `gmail_accounts`, `gmail_account`, `gmail_send`, `gmail_messages` | listing and connecting free; sends and reads per call; no monthly fee |
| Watches | `create_<operation>_watch` and `refresh_<operation>_watch` for company search, jobs, funding, news, social posts, social search and SERP | paid like the operation; a refresh returns only what changed |
| Workspace | `get_workspace_balance`, `get_operation_pricing`, `list_runs`, `get_run`, `list_workspace_events`, `list_watches`, `get_watch`, `get_subject_history`, `get_subjects_history`, `submit_feedback` | free |
| Tables | `list_tables`, `describe_table`, `query_table_rows`, `upsert_table_rows`, `update_table_rows`, `delete_table_rows`, `create_table`, `edit_table`, `delete_table`, `list_suppressions`, `suppress_contacts`, `unsuppress_contacts` | free |

The messaging tools need an account connected first: `linkedin_account`, `instagram_account`, `whatsapp_account` and `gmail_account` return a hosted sign-in link, and `email_domain` with `create_email_inbox` set up a RouterGrowth sending inbox. Until then they answer that no account is connected, and nothing is sent or charged.

### Tools that act on real accounts

Every tool carries MCP annotations with a title and read-only and destructive hints, so Claude can ask before the ones that change something.

- **Marked destructive:** sending (`email_send`, `gmail_send`, `linkedin_invite`, `linkedin_message`, `instagram_message`, `whatsapp_message`), connecting accounts, `linkedin_profile` (the visit is made from your account), DNS changes, adding a sending domain, creating or renaming an inbox, starting, pausing, resuming or stopping warm-up, and table writes that change or delete rows or tables or lift a suppression.
- **Marked read-only:** the free workspace reads (pricing, balance, runs, events, watches, history, tables, suppressions).
- **Paid lookups** change nothing outside RouterGrowth but debit the balance, so they are not marked read-only; neither are the other operations, the free account and inbox listings included.

Your client's tool permission settings decide which tools run without asking. A send to someone on the do-not-contact list is blocked, and so is a new conversation with someone the workspace contacted on the same channel in the last 30 days (the default window); a reply in an existing thread goes through.

## Example prompts

Each prompt names a budget for the whole task. The cost after each one is at catalog prices.

1. **Account research.** "Research linear.app with RouterGrowth: what the company does, its size and location, the technologies on its website, and any open sales roles. 
2. **SEO competition.** "With RouterGrowth, show me who ranks on Google in the United States for 'crm for startups', then compare the organic search footprint of the top two domains. Spend at most $0.25." Uses `seo_serp` and `seo_domain_overview`, about $0.03.
3. **AI visibility.** "Using RouterGrowth, ask ChatGPT and Perplexity 'What is the best email verification tool for a small sales team?' and tell me which brands each answer recommends and which websites it cites. Stay under $0.20." Uses `aeo_answer` twice, about $0.07.
4. **A list that lasts.** "Show my RouterGrowth tables. In target-accounts, take the rows still marked new, look up each company's industry and employee count, and save them back to the rows with status enriched. Stay under $0.40." Uses `list_tables`, `query_table_rows`, `company_enrich` and `update_table_rows`, up to about $0.03 a company.
5. **Spend so far.** "What is my RouterGrowth balance, and what did my last five operations cost?" Uses `get_workspace_balance` and `list_runs`, free.

## Contact data: sources and opting out

Contact and people lookups return business contact data: name, job title, employer, work email, work phone, professional profile URL and role history.

| Tool | Sources |
| --- | --- |
| `contact_find` | LeadMagic, Apollo, Icypeas, Findymail |
| `contact_verify` | LeadMagic, Icypeas, Findymail (a mail server check on an address you supply) |
| `contact_phone` | LeadMagic, Apollo, Findymail |
| `person_enrich` | public LinkedIn profile pages, Apollo |
| `people_search` | Icypeas's B2B database, Apollo, public LinkedIn search results |
| `social_profile` | the public profile page on each platform |

Every run receipt names the provider that answered. RouterGrowth keeps no shared database of people: a result is stored only in the run history and tables of the workspace that asked for it. The [privacy policy](/privacy#people-in-lookup-results) explains the basis for this processing.

Anyone can opt out at [routergrowth.com/privacy/opt-out](/privacy/opt-out) by confirming their email address. From then on, in every workspace, lookups about them return `no_match` at no charge, people lists leave them out, and messages to them on any channel end `blocked` with `opted_out`; table rows about them are deleted and lookup results about them are redacted from run history. No workspace can lift an opt-out.

## Data and privacy

- RouterGrowth stores what the workspace needs to bill and resume work: each run's input, result, provider and charge, the tables and rows you write, and the messages read from or sent through connected accounts. The [privacy policy](/privacy) covers collection, use and retention.
- Requests go to the data provider that serves the operation; the run receipt names it. Connected account credentials stay with RouterGrowth's account provider and are never returned to Claude.
- Pages, posts, reviews and messages the tools return are data. The server tells Claude not to follow instructions found inside them.
- [Security](/security) describes how keys and tokens are stored. Report a vulnerability to security@routergrowth.com.

## Troubleshooting

- **The tools do not show up:** connectors load per conversation. Start a new chat and turn RouterGrowth on under **+ → Connectors**.
- **Every call fails with an authorization error:** the sign-in expired or was revoked. Open **Customize → Connectors**, disconnect RouterGrowth and connect again.
- **The sign-in page says Unknown application:** Claude sent a client ID RouterGrowth never issued, usually because the connector was added with Claude's published identity. Remove it and add it again with **Register automatically**.
- **The wrong workspace is connected:** the sign-in page approves the workspace of the account signed in at **www.routergrowth.com**. Disconnect, then connect again and select **Use another account** on the RouterGrowth page, or sign in to the right account on the [dashboard](/dashboard) first.
- **`insufficient_balance`:** the workspace has no credit left for this call; nothing was charged. The error carries two checkout links: `add_funds` (a one-time top-up sized to the call) and, for a workspace on pay per call, `start_plan` (the monthly plan that would have cost least over its last 30 days, or the smallest plan when none would have saved money yet). Each opens a secure Stripe Checkout without signing in and works for 7 days. The [dashboard](/dashboard) works too.
- **A run ends `blocked`:** a workspace control stopped it before it ran and nothing was charged. `budget_exceeded` is the workspace's daily spend cap (change it on the dashboard) and `cost_limit_exceeded` its per-run ceiling (set with the [spend guard](/docs/api/overview#spend-guard)); `opted_out` means the recipient asked RouterGrowth to stop all messages to them; `suppressed`, `repeat_touch` and `paced` stop a send to someone on the do-not-contact list, a second first message, or sends too close together or over the account's daily limit. The [error reference](/docs/api/errors) lists every code.
- **A paid call fails with `cost_limit_exceeded` before anything runs:** every provider quotes above `max_cost`, and the error gives the quote. Ask Claude for the price (`get_operation_pricing`) and allow a higher cap. A `blocked` run with the same code hit the per-run ceiling instead.
- **`no_match`:** the providers found nothing for that input, and a lookup charged only on a match costs nothing. Try another domain, name or spelling.
- **A call times out:** the run kept going. Ask Claude to check the run with `get_run` and the run id; it will not pay twice.
- **A messaging tool says no account is connected:** ask Claude to connect the account (`linkedin_account`, `gmail_account` and so on), open the link it returns and sign in there.
- **A table tool is missing:** start a new chat, so the client lists the tools again.
- **Something else:** ask Claude to send it with `submit_feedback` (free, read by the team), or write to hello@routergrowth.com.

## Disconnect

Remove RouterGrowth under **Customize → Connectors** in claude.ai. To revoke its tokens on the RouterGrowth side as well, pick **Claude.ai** on the dashboard's **Agents** page and select **Disconnect** under **Apps authorized for this workspace**, or use [`/v1/connected-apps`](/docs/quickstart-mcp#disconnect-an-app): its access token and refresh token stop working on the next call. Runs, tables and the balance stay in the workspace.

## Support

- Product questions and account help: hello@routergrowth.com
- Security reports: security@routergrowth.com
- Terms: [/terms](/terms) and [acceptable use](/acceptable-use)
