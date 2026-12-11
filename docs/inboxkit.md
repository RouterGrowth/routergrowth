# InboxKit

Connect your own InboxKit account to RouterGrowth with your own API key, then let your agent watch your cold-email infrastructure with the same RouterGrowth key, over REST, the CLI or MCP: mailboxes, domains, DNS health, sending and bounce statistics, warm-up, inbox placement tests and blacklist monitoring. You keep paying InboxKit for your plan; the calls here are free.

Everything on this page reads. Nothing here buys a mailbox, changes a DNS record, cancels anything or touches your billing.

## Capabilities

| Capability | What it does | Price |
| --- | --- | --- |
| `inboxkit.accounts` | Lists the InboxKit accounts this workspace has connected, each with its status | Free |
| `inboxkit.account` | Gives a link to connect an account, checks one, or disconnects it | Free |
| `inboxkit.mailboxes` | Your mailboxes: address, platform, status, renewal date | Free |
| `inboxkit.domains` | Your domains: status, mailboxes on each, nameserver state | Free |
| `inboxkit.dns` | MX, SPF, DKIM and DMARC health of up to 50 domains | Free |
| `inboxkit.health` | Sends, replies and bounces for the workspace and by mailbox | Free |
| `inboxkit.warmup` | Warm-up health, inbox rate and daily volume by mailbox | Free |
| `inboxkit.placement` | Inbox placement tests and where each email landed | Free |
| `inboxkit.monitoring` | Blacklist, DNS and bounce watch by domain, with open alerts | Free |

Use [inspect](/docs/api/inspect) for each capability's current schema.

## Connect an account

Run `inboxkit.accounts` first, so you reuse a connection that already exists, then ask for a link:

```bash
routergrowth run -c inboxkit.accounts -i '{}' --wait 30
routergrowth run -c inboxkit.account -i '{"name":"main"}' --wait 30
```

Open the returned `connect_url`. It is a RouterGrowth page that names the workspace it connects to. Paste your InboxKit API key there: you find it in the InboxKit dashboard, under Settings, in the API & MCP tab. The link lasts 15 minutes and works once.

The key is never an input of a call. Do not paste it into a conversation with your agent, and an agent should never ask for it: it only hands over the link.

Run the same `inboxkit.account` call again to confirm `connected: true`. The result names the InboxKit team and shows the last four characters of the key (`key_hint`), so you can tell two connections apart. `status` is `OK` when connected, `PENDING` while no key has been pasted, `REVOKED` once InboxKit refuses the key.

A workspace can hold several connections, one per InboxKit account (an agency and each client). Name each one and pass that name as `account_id` on the other calls.

To remove a connection and delete its stored key:

```bash
routergrowth run -c inboxkit.account -i '{"name":"main","disconnect":true}' --wait 30
```

## How your key is kept

An InboxKit API key opens the whole InboxKit account, and InboxKit has no read-only keys. So the limits are on our side:

- **Only reads.** The calls on this page are the only ones RouterGrowth makes with your key. It never orders, buys, cancels, renews, repairs DNS, exports to a sequencer, changes forwarding, reads mailbox passwords or reads your mail.
- **Encrypted at rest.** The key is encrypted before it is stored, with a secret that is not in the database. It is tied to your workspace and to that one connection.
- **Never shown again.** No call, page, run history or receipt returns the key. A connection shows its last four characters only.
- **Gone when you disconnect.** Removing the connection deletes the stored key.

You can end access at any time from InboxKit's side too: rotate the key in the API & MCP tab. The connection then reads `REVOKED`, and `inboxkit.account` gives a link to paste the new key.

## Workspaces

InboxKit groups mailboxes and domains into workspaces. When your account has one, every call reads it. When it has several, pass `workspace` with its name:

```bash
routergrowth run -c inboxkit.mailboxes -i '{"workspace":"Client B","status":"active"}' --wait 30
```

A call that leaves `workspace` out on an account with several is refused with their names.

## Examples

Mailboxes that need attention:

```bash
routergrowth run -c inboxkit.mailboxes -i '{"status":"renewal_failed"}' --wait 30
routergrowth run -c inboxkit.health -i '{"period":30,"bounce_threshold":5}' --wait 30
```

`inboxkit.health` returns three things: the totals for the period, each mailbox's last 7 days, and the mailboxes whose bounce rate over the last 30 days is above the threshold. Warm-up traffic is not counted as sent.

DNS health of a few domains:

```bash
routergrowth run -c inboxkit.dns -i '{"domains":["acme-mail.com","getacme.io"]}' --wait 30
```

Each domain comes back `healthy`, `issues_found` or `critical`, with the record that is missing or wrong and the value it should have. Nothing is repaired from here.

One placement test:

```bash
routergrowth run -c inboxkit.placement -i '{}' --wait 30
routergrowth run -c inboxkit.placement -i '{"test_code":"IPT-ABC123XYZ"}' --wait 30
```

`inboxkit.monitoring` needs InfraGuard switched on for at least one domain in InboxKit; without it the call answers `no_match`.

## Send from these mailboxes

InboxKit creates and warms mailboxes; it does not send. To send from one with your agent, connect the mailbox itself, once, with its provider's own sign-in:

```bash
routergrowth run -c googlemail.account -i '{"name":"sales-1"}' --wait 30   # a Google Workspace mailbox
routergrowth run -c outlook.account -i '{"name":"sales-2"}' --wait 30      # a Microsoft 365 mailbox
```

Open `connect_url` and sign in as that mailbox, with the password InboxKit shows for it. Then send and read replies:

```bash
routergrowth run -c googlemail.send -i '{"account_id":"sales-1","to":["bob@buyer.io"],"subject":"Quick question","text":"Hi Bob"}' --wait 30
routergrowth run -c googlemail.messages -i '{"account_id":"sales-1","folder":"inbox","limit":5}' --wait 30
```

There is no monthly price per connected mailbox: you pay per send and per read. Your suppression list and the repeat first-touch guard apply as on every email send. A mailbox you already send from with a sequencer can stay there; this is for sends your agent makes itself.

## Loops

A loop can send from a connected mailbox: in review mode `googlemail.send` and `outlook.send` are left as drafts for your approval.

A loop can run every read on this page on a schedule, for example a morning check of bounces and blacklists. `inboxkit.account` is not available to a loop: connecting an account needs a person.
