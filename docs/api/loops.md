# Loops

A loop is a go-to-market job you set once and that runs by itself: instructions in plain words, a schedule, and the most one run may spend. Think of a cron job whose job is written in plain words and done by an agent. Any job you can describe with the [catalog](/docs/api/discover) can be a loop. When it is due, an agent does the job with your workspace's own tools and prices, keeps its lists in [watches](/docs/api/watch) and [tables](/docs/api/tables) so it reports only what is new. The workspace owner gets one email a day at most, with every loop that had something to tell.

```text
Every weekday at 08:00, find French SaaS companies that posted an SDR job this week,
find the head of sales at each new one, verify the email, save them to sdr-hiring-fr
and draft a first email to each.
```

Loops are in early access: they are switched on per workspace. Write to hello@routergrowth.com to have them on yours. Until then the two tools are not listed and `/v1/loops` answers `403`.

Three rules hold on every run, whatever the instructions say:

- **One cap covers everything.** `max_cost_per_run` covers the data calls and the agent that does the job. No paid call starts once it is reached, so a run can end over it by one call's price at most.
- **You decide who sends.** With `send_mode: "review"`, the default, an email, a LinkedIn invite, message or comment, an Instagram or WhatsApp message the loop wants out is saved on the run as a draft, and nothing leaves until you send the drafts. With `send_mode: "auto"` the loop sends them by itself, through the same checks as any send, up to `max_sends_per_run` a run; what goes past that is drafted. Anything that buys or sets up (a domain, an inbox, a warm-up, a connected account) is refused inside a loop in both modes.
- **Your instructions are the only instructions.** What the tools return (pages, posts, profiles) is read as data.

## From your agent

Over [MCP](/docs/quickstart-mcp), two tools: `loop` sets up, changes and runs loops and sends their drafts, `loops` reads them. The usual path is to do the job once in a conversation, look at the result and the cost, then say "run this every weekday at 8". The agent saves it with `loop`:

```json
{"action": "create", "name": "SDR hiring signals France",
 "prompt": "Find French SaaS companies that posted an SDR job this week. For each new company, find the head of sales and verify the email. Save them to the table. Draft a first email to each, three sentences, citing the posting.",
 "schedule": {"every": "weekday", "at": "08:00", "timezone": "Europe/Paris"},
 "max_cost_per_run": "2.00", "table": "sdr-hiring-fr", "run_now": true}
```

The next morning, "what did my loop find?" reads the last run with `loops`, and "send them" sends its drafts with `loop` (`action: "send_drafts"`). Once the drafts read the way you want, "let it send by itself" switches the loop to `send_mode: "auto"`. Your agent asks before it saves a loop that sends on its own.

## Create a loop

```text
POST /v1/loops
```

```bash
curl -X POST https://api.routergrowth.com/v1/loops \
  -H "Authorization: Bearer $ROUTERGROWTH_API_KEY" -H "Content-Type: application/json" \
  -d '{"name": "SDR hiring signals France",
       "prompt": "Find French SaaS companies that posted an SDR job this week. Report the new ones.",
       "schedule": {"every": "weekday", "at": "08:00", "timezone": "Europe/Paris"},
       "max_cost_per_run": "2.00", "table": "sdr-hiring-fr"}'
```

| Field | Required | What it is |
| --- | --- | --- |
| `name` | yes | a short label, at most 80 characters |
| `prompt` | yes | the job in plain words, complete enough to do with no one to ask: who or what to find, the filters, what to enrich, where to save it, what to draft and in which words |
| `schedule.every` | no | `day` (default), `weekday` or `week`. A loop runs once a day at most |
| `schedule.at` | no | 24-hour time, default `08:00` |
| `schedule.timezone` | no | an IANA time zone such as `Europe/Paris`, default `UTC` |
| `schedule.on` | no | weekly loops: `mon` to `sun`, default `mon` |
| `max_cost_per_run` | yes | USD cap for one run, from `0.25` to `25`, data calls and the agent together |
| `table` | no | a workspace table the loop lands its records in, so the list builds up across runs |
| `send_mode` | no | `review` (default): messages the loop wants to send wait as drafts for your go-ahead. `auto`: the loop sends them by itself |
| `max_sends_per_run` | no | `auto` loops: the most messages one run may send by itself, 1 to 200, default 20. What goes past it waits as a draft |
| `model` | no | the model the loop's agent runs on: `haiku` (quickest, lowest cost), `sonnet`, `opus` or `fable` (the most capable, highest cost). Left out, the loop runs on the default, `opus`. Its tokens are billed inside `max_cost_per_run`. `default` on an update goes back to the default |
| `effort` | no | how hard the agent works on each run: `low`, `medium` (default) or `high`. Higher reads and checks more, and uses more tokens |
| `notify` | no | which runs go into the workspace's daily email: `changes` (default: only when something is new, sent or waiting), `always` or `never`. The email itself is switched off or on for the whole workspace with `POST /v1/email-alerts` (`{"mode": "off"}` or `{"mode": "daily"}`), or in the app under Settings, Email alerts |
| `memory` | no | on `update`: the loop's notes, as the whole list of short texts (20 at most). Each run reads them before it starts and may add up to three of its own as it ends (`finish.learned`), or drop one it found wrong. A loop shows them as `memory`: `[{text, at, by}]`, `by` being `agent` or `user` |
| `run_now` | no | `true` also starts a first run |

Answers `201` with the loop. A workspace keeps up to 10 active loops.

```json
{
  "loop": {"loop_id": "lop_...", "name": "SDR hiring signals France", "status": "active",
           "schedule": {"every": "weekday", "at": "08:00", "timezone": "Europe/Paris",
                        "text": "every weekday at 08:00 (Europe/Paris)"},
           "max_cost_per_run": "2", "table": "sdr-hiring-fr", "notify": "changes",
           "send_mode": "review", "max_sends_per_run": null,
           "model": "opus", "effort": "medium",
           "next_run_at": "2026-11-11T07:00:00+00:00", "last_run_at": null, "runs": 0}
}
```

## Read loops and runs

```text
GET /v1/loops                         every loop, with its last run
GET /v1/loops/{loop_id}               one loop and its recent runs
GET /v1/loops/runs/{loop_run_id}      one run in full; ?wait=60 holds while it is still going
```

A run carries the report, what it cost, how many messages it sent by itself and every draft:

```json
{
  "run": {"loop_run_id": "lpr_...", "loop_id": "lop_...", "status": "succeeded", "done": true, "trigger": "schedule",
          "headline": "4 new companies hiring an SDR",
          "summary": "4 new postings since yesterday. Head of sales found and verified at 3 of them, saved to sdr-hiring-fr. 3 first emails are drafted.",
          "new": 4, "sent": 0,
          "cost": {"total": "0", "data": "0.27", "agent_model": "0.34", "currency": "USD"},
          "drafts": [{"id": 1, "capability": "email.send", "status": "pending",
                      "input": {"from": "you@yourdomain.com", "to": "head.of.sales@example.com",
                                "subject": "Your SDR opening", "text": "..."}}]}
}
```

`status` is `running`, `succeeded`, `failed` or `skipped` (the balance was empty). Three runs in a row that do not finish pause the loop, and the owner is told why. The data calls a run made are ordinary [runs](/docs/api/runs), listed with the rest.

## Send or dismiss drafts

Drafts are what a loop in `review` mode wants to send, and what an `auto` loop wanted to send past its limit.

```text
POST /v1/loops/runs/{loop_run_id}/drafts
```

```bash
curl -X POST https://api.routergrowth.com/v1/loops/runs/lpr_.../drafts \
  -H "Authorization: Bearer $ROUTERGROWTH_API_KEY" -H "Content-Type: application/json" \
  -d '{"action": "send", "drafts": [1, 2]}'
```

`action` is `send` (default) or `dismiss`; leave `drafts` out to act on every pending draft. Each draft is sent exactly as written, through the same path as any [run](/docs/api/run): its price, the suppression list and the repeat-send guard apply, and sending the same draft twice replays the first send.

## Change, pause, run now, delete

```text
PATCH  /v1/loops/{loop_id}        any field of the loop, send_mode included; "status": "paused" or "active" pauses or resumes it
POST   /v1/loops/{loop_id}/run    start a run outside the schedule (202, read it by its loop_run_id)
DELETE /v1/loops/{loop_id}        remove the loop and its run reports
```

Deleting a loop keeps the runs it paid for in the run log and the ledger, and keeps its watches and tables: they belong to the workspace.

## What a run costs

Two lines add up to a run's cost, and `max_cost_per_run` caps their sum:

- **The data calls**, each billed like any run at your workspace's price.
- **The agent**, billed as `model_charge` in the [wallet](/docs/api/wallet): the model's token cost at your workspace's rate, one entry per run.

A run that finds nothing new costs the refresh of its watches and a short agent turn. Keep the instructions specific and the cap close to what a normal run needs: the cap is a ceiling, and the agent is told not to spend to fill it.
