# Postiz

Connect your own Postiz account to RouterGrowth with your own API key, then let your agent run your social calendar with the same RouterGrowth key, over REST, the CLI or MCP: see the channels you connected in Postiz, save posts and threads as drafts, schedule or publish them, and read what went out and how it did. You keep paying Postiz for your plan; the calls here are free.

## Capabilities

| Capability | What it does | Price |
| --- | --- | --- |
| `postiz.accounts` | Lists the Postiz accounts this workspace has connected, each with its status | Free |
| `postiz.account` | Gives a link to connect an account, checks one, or disconnects it | Free |
| `postiz.channels` | The social channels connected in Postiz: platform, name, handle | Free |
| `postiz.posts` | The posts between two dates: state, date, link, error | Free |
| `postiz.post` | One post or thread on one or more channels: draft, scheduled or published now | Free |
| `postiz.analytics` | The numbers Postiz keeps for a channel or one post | Free |

Use [inspect](/docs/api/inspect) for each capability's current schema.

## Connect an account

Run `postiz.accounts` first, so you reuse a connection that already exists, then ask for a link:

```bash
routergrowth run -c postiz.accounts -i '{}' --wait 30
routergrowth run -c postiz.account -i '{"name":"main"}' --wait 30
```

Open the returned `connect_url`. It is a RouterGrowth page that names the workspace it connects to. Paste your Postiz API key there: you find it in Postiz, under Settings, Public API. The link lasts 15 minutes and works once.

The key is never an input of a call. Do not paste it into a conversation with your agent, and an agent should never ask for it: it only hands over the link.

Run the same `postiz.account` call again to confirm `connected: true`. The result names the Postiz organization and shows the last four characters of the key (`key_hint`). `status` is `OK` when connected, `PENDING` while no key has been pasted, `REVOKED` once Postiz refuses the key.

A workspace can hold several connections, one per Postiz account (an agency and each client). Name each one and pass that name as `account_id` on the other calls.

This works with Postiz cloud accounts. A self-hosted Postiz is not supported yet.

To remove a connection and delete its stored key:

```bash
routergrowth run -c postiz.account -i '{"name":"main","disconnect":true}' --wait 30
```

## Post

Pick the channels first:

```bash
routergrowth run -c postiz.channels -i '{}' --wait 30
```

Then post. `channels` takes a `channel_id`, a handle or a name from that list. Without `mode`, the post is saved as a draft in your Postiz calendar and nothing is published:

```bash
routergrowth run -c postiz.post -i '{"channels":["acmehq"],"text":"We shipped the new dashboard today."}' --wait 30
```

Schedule it, on two channels at once, with an image:

```bash
routergrowth run -c postiz.post -i '{"channels":["acmehq","Jane Doe"],"text":"We shipped the new dashboard today.","mode":"schedule","date":"2026-12-15T09:00:00Z","media_urls":["https://acme.com/card.png"]}' --wait 30
```

| Field | What it does |
| --- | --- |
| `mode` | `draft` (default) saves it in Postiz, `schedule` queues it for `date`, `now` publishes at once |
| `date` | When it goes out, with its time zone: `2026-12-15T09:00:00Z` or `2026-12-15T10:00:00+01:00` |
| `thread` | Instead of `text`: several texts, posted as replies to one another |
| `media_urls` | Public https links to images (jpeg, png, gif, webp) or an mp4, attached to the first entry |
| `settings` | A network's own Postiz settings, by platform or by `channel_id` |
| `short_links` | Let Postiz shorten the links in the text; off by default |

X, LinkedIn, Threads, Bluesky and Instagram post with no settings. Reddit, YouTube, TikTok and a few others need theirs, as Postiz names them:

```bash
routergrowth run -c postiz.post -i '{"channels":["reddit"],"text":"What we learned moving to usage pricing.","mode":"now","settings":{"reddit":{"subreddit":[{"value":{"subreddit":"SaaS","title":"What we learned moving to usage pricing","type":"self","url":"","is_flair_required":false}}]}}}' --wait 30
```

The same text goes to every channel named in one call. To word a post differently for each network, make one call per channel.

A post made with `schedule` or `now` comes back with its `post_id`. The link, or the error when a network refused it, shows in `postiz.posts` once Postiz has published it.

If a call times out, read `postiz.posts` before sending it again: the post may already be saved.

## Read what went out

```bash
routergrowth run -c postiz.posts -i '{"start":"2026-12-01","end":"2026-12-31","state":"published"}' --wait 30
routergrowth run -c postiz.analytics -i '{"channel_id":"cm4ean69r0003w8w1cdomox9n","days":30}' --wait 30
routergrowth run -c postiz.analytics -i '{"post_id":"post_123"}' --wait 30
```

`postiz.posts` defaults to the last 7 days and the next 30. `state` is `queue`, `published`, `error` or `draft`. What `postiz.analytics` returns depends on the network: some report followers and impressions, some report nothing.

## How your key is kept

A Postiz API key opens the whole Postiz account, and Postiz has no narrower keys. So the limits are on our side:

- **Only these calls.** The calls on this page are the only ones RouterGrowth makes with your key. It never deletes a post, never disconnects or connects a channel, and never changes a post after it is made.
- **Encrypted at rest.** The key is encrypted before it is stored, with a secret that is not in the database. It is tied to your workspace and to that one connection.
- **Never shown again.** No call, page, run history or receipt returns the key. A connection shows its last four characters only.
- **Gone when you disconnect.** Removing the connection deletes the stored key.

You can end access at any time from Postiz's side too: rotate the key in Settings. The connection then reads `REVOKED`, and `postiz.account` gives a link to paste the new key.

## Limits

Postiz limits how many posts an account can create per hour through its API. A call over the limit fails with Postiz's own message and nothing is posted: wait and send it again. One call can carry up to 20 channels, so batch a post across channels rather than making one call each.

## Loops

A loop in review mode leaves every `postiz.post` as a draft in RouterGrowth for your approval: nothing reaches Postiz until you approve it. A loop in auto mode makes the call, and the call's own `mode` then decides whether Postiz keeps a draft, schedules or publishes.

`postiz.account` is not available to a loop: connecting an account needs a person.
