# Team access

Several people can work in one RouterGrowth workspace, each with their own sign-in, their own API keys and their own connected apps, all running calls on the workspace's one balance. People are free: the team pays per call, not per seat. This page covers roles, invites, who uses which mailbox, account and list, switching between workspaces and the REST routes behind the dashboard's **Team** tab.

## Roles

| Role | Can do |
| --- | --- |
| Owner | Everything an admin can. The person who created the workspace; cannot be removed or demoted. |
| Admin | Invite and remove people, change roles, allocate mailboxes, accounts and lists, manage webhooks, and handle billing: card top-ups, the monthly plan, auto top-up, the daily spend guard, invoices. |
| Member | Run calls, use the mailboxes and accounts allocated to them and the team's lists, connect their own sending accounts, make their own API keys and connect apps such as Claude or ChatGPT. No billing beyond a USDC top-up, no team changes. |

What a credential may do follows the person behind it. A dashboard session or a connected app acts with its user's role; an API key acts with the role of the member who created it, so a member's key cannot change billing either. A key made before teams existed has no creator and acts as an admin.

Members revoke the API keys and disconnect the apps they made themselves; admins can revoke any of them.

## Invite someone

Open **Settings → Team** in the [dashboard](/dashboard), type the address and pick **Member** or **Admin**. Only admins with a verified email can invite, up to 30 invites a day per workspace.

The person gets an email with a link that works once, for 14 days. Someone new to RouterGrowth picks a password on that page and lands in the workspace. Someone who already has an account signs in as the invited address and clicks **Join**; their own workspace stays theirs. Signing in for the first time with Google, GitHub or an emailed code also joins the workspace that invited the address. **Resend** replaces the link (the old one stops working) and **Cancel** withdraws it.

The link proves the invited inbox, so it is only ever sent to that inbox: an admin never sees it.

## Allocate mailboxes, accounts and lists

Admins use every mailbox, connected account and list of the workspace. For members, an admin decides under **Settings → Team → Access** in the [dashboard](/dashboard), with one tick box per member:

- **Mailboxes and connected accounts** (an inbox on your domain, a Gmail, LinkedIn, Instagram or WhatsApp account): a member uses one only when it is allocated to them, or when they created or connected it themselves. With nobody ticked, only admins use it. So a new hire cannot read your Gmail or send from your LinkedIn until you say so.
- **Lists** ([tables](/docs/api/tables)): every list is open to the whole team until you tick people on it. Then only they, and admins, see and change it.

The rule holds everywhere a member works: the dashboard, the RouterGrowth app, Claude or ChatGPT, the CLI and their API keys. An account that is not theirs is left out of `linkedin.accounts`, `gmail.accounts` and `email.inboxes`, and a call that names it answers `forbidden` with who to ask. A restricted list is left out of `GET /v1/tables` and answers `forbidden` to someone who is not on it.

What comes out of an account follows the account:

- **Runs:** a member sees the runs made on a mailbox or an account (messages read, messages sent) only when they made them. Every other run of the workspace stays visible to everyone.
- **Replies:** on `GET /v1/events`, a member gets the events of the mailboxes and accounts they hold. A webhook receives every account's events, so in a team only admins add, change or read webhooks.
- **Loops and watches:** a loop runs with its author's access, and a member sees and changes only the loops they set up. A watch on a mailbox or an account belongs to whoever saved it.

A key made before teams existed has no person behind it and acts as an admin; make new keys per person to have these rules apply to them. When someone is removed, what was allocated to them goes back to admins only.

## Switch workspace

Someone in more than one workspace switches from the menu under the workspace name in the dashboard sidebar. Sign-in opens the workspace you last used. When you connect Claude, ChatGPT or another app over OAuth, the consent page asks which workspace the app reaches; the app stays bound to that workspace.

## Remove someone or leave

An admin removes a member from the Team tab; a member can leave. Their sign-ins and connected apps on that workspace, and the API keys they created there, stop working at once. The runs they made stay in the workspace's history. The owner stays: to hand a workspace to someone else, write to hello@routergrowth.com.

## REST routes

Team changes need a dashboard session (`rg_sess_`); a key or a connected app gets `forbidden`, so a leaked key cannot let anyone in.

| Route | What it does |
| --- | --- |
| `GET /v1/team` | People with their roles, open invites, your role and whether you can manage the team. |
| `POST /v1/team/invites` | `{"email", "role"}`, the role `member` (default) or `admin`. Admins. |
| `DELETE /v1/team/invites/{id}` | Cancel an open invite. Admins. |
| `PATCH /v1/team/members/{user_id}` | `{"role"}`, `member` or `admin`. Admins; the owner's role does not change. |
| `DELETE /v1/team/members/{user_id}` | Remove someone (admins) or leave (your own id). |
| `GET /v1/team/access` | Every mailbox, connected account and list with the people it is allocated to. Admins. |
| `PUT /v1/team/access/{kind}/{id}` | `{"user_ids": [...]}`: allocate one `account` or `list` to exactly these people; an empty array clears it. Admins. |
| `GET /v1/workspaces` | Your workspaces and the invites waiting for your verified address. |
| `POST /v1/workspaces/switch` | `{"organization_id"}`: returns a session for that workspace and signs out the current one. |
| `POST /v1/team/invites/{id}/accept` | Join a workspace listed under `invites` above. Returns a session for it. |
| `POST /v1/team/invites/{id}/decline` | Decline it. |

`GET /v1/auth/whoami` returns your `role` in the current workspace, and `GET /v1/api-keys` shows who made each key (`created_by`).
