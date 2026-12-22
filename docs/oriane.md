# Oriane

Connect your own Oriane workspace to RouterGrowth with your own API key, then let your agent search public Instagram, TikTok and YouTube videos with the same RouterGrowth key, over REST, the CLI or MCP: posts, reels, shorts and videos by what is said in them, shown on screen or written in the caption, and the creators behind them. Oriane bills each search to your own workspace, as on its own API; the calls here are free.

## Capabilities

| Capability | What it does | Price |
| --- | --- | --- |
| `oriane.accounts` | Lists the Oriane workspaces this workspace has connected, each with its status | Free |
| `oriane.account` | Gives a link to connect a workspace, checks one, or disconnects it | Free |
| `oriane.contents` | Posts, reels, shorts and videos whose transcript, on-screen text or caption holds a phrase | Free here, billed by Oriane |
| `oriane.profiles` | Creators by words in their bio or name, or one account by its handle | Free here, billed by Oriane |

Use [inspect](/docs/api/inspect) for each capability's current schema.

## Connect a workspace

Run `oriane.accounts` first, so you reuse a connection that already exists, then ask for a link:

```bash
routergrowth run -c oriane.accounts -i '{}' --wait 30
routergrowth run -c oriane.account -i '{"name":"main"}' --wait 30
```

Open the returned `connect_url`. It is a RouterGrowth page that names the workspace it connects to. Paste your Oriane API key there: you find it in the Oriane app, under Billing, API. The link lasts 15 minutes and works once.

The key is never an input of a call. Do not paste it into a conversation with your agent, and an agent should never ask for it: it only hands over the link.

Run the same `oriane.account` call again to confirm `connected: true`. The result names the Oriane workspace and shows the last four characters of the key (`key_hint`). `status` is `OK` when connected, `PENDING` while no key has been pasted, `REVOKED` once Oriane refuses the key.

A workspace can hold several connections, one per Oriane workspace. Name each one and pass that name as `account_id` on the other calls.

To remove a connection and delete its stored key:

```bash
routergrowth run -c oriane.account -i '{"name":"main","disconnect":true}' --wait 30
```

## Search videos

```bash
routergrowth run -c oriane.contents -i '{"query":"cold brew","platform":"tiktok","min_views":10000,"sort":"views","limit":10}' --wait 30
```

The phrase is matched in three places at once: what is said (`transcript`), what is written on screen and the caption. Each result says where it matched (`matched`: `spoken`, `on_screen`, `caption`), with the link, the author, the date and the views, likes, comments and shares Oriane last read.

| Field | |
| --- | --- |
| `query` | The phrase to find, matched as written |
| `platform` | `instagram`, `tiktok` or `youtube`; all three when left out |
| `handle` | Only the posts of this account |
| `min_views` | Only posts with at least this many views |
| `published_after`, `published_before` | Dates such as `2026-12-01` |
| `sort` | `recent` (default), `views` or `engagement` |
| `limit` | 1 to 100, default 10 |

## Find creators

```bash
routergrowth run -c oriane.profiles -i '{"query":"coffee roaster","platform":"instagram","min_followers":10000}' --wait 30
routergrowth run -c oriane.profiles -i '{"handle":"acme.coffee","platform":"instagram"}' --wait 30
```

`query` is matched in the bio and the display name; `handle` finds one account. Results come with the most followed first.

## What Oriane covers

Oriane indexes profiles with at least 5,000 followers and their posts of about the last two years. Transcripts exist for videos with at least 5,000 views. A new post can take up to a week to appear, and the counts are those of Oriane's last read. A search with no result is a miss, not an error.

## How your key is kept

An Oriane API key opens the whole Oriane workspace and its credits. So the limits are on our side:

- **Only these calls.** The searches on this page and the read of the workspace's name are the only calls RouterGrowth makes with your key. It never starts a live acquisition or a background task with it.
- **Encrypted at rest.** The key is encrypted before it is stored, with a secret that is not in the database. It is tied to your workspace and to that one connection.
- **Never shown again.** No call, page, run history or receipt returns the key. A connection shows its last four characters only.
- **Gone when you disconnect.** Removing the connection deletes the stored key.

You can end access at any time from Oriane's side too: revoke the key in the Oriane app. The connection then reads `REVOKED`, and `oriane.account` gives a link to paste a new key.

## Loops

A loop can run both searches on a schedule, for example a morning watch of new videos that say your brand's name. `oriane.account` is not available to a loop: connecting a workspace needs a person.
