---
name: deliverability-watch
description: >-
  Run the daily deliverability check on a RouterGrowth workspace's cold email
  inboxes: read every inbox's warm-up status and 14-day spam rate
  (email_warmup_status), each sending domain's MX, SPF, DKIM and DMARC
  (email_domain_health), its blacklist listings (email_blacklist_status) and
  the bounces and spam complaints since the last run (list_workspace_events),
  give each inbox a verdict (healthy, watch, at risk, retire), rest the at-risk
  ones from cold sending by writing a cap the sending skills obey, and report
  what is hurting with the fix for each. Paid fixes (a blacklist monitor, a
  placement test, a DNS change, a warm-up change) are proposed with their
  price and wait for approval. Use when the user says "check deliverability",
  "are my inboxes healthy", "why am I landing in spam", "run the
  deliverability watch", "am I blacklisted", "which mailboxes are at risk", or
  wants a daily check before the day's sends.
license: MIT
metadata:
  version: "0.5.0"
  author: RouterGrowth
  homepage: https://www.routergrowth.com/skills/deliverability-watch
---

# Deliverability watch

One pass over the workspace's sending domains and inboxes, meant to run each morning before anything is sent. You read the health signals, decide which inboxes may send cold email today and how much, write that decision where the sending skills read it, and tell the user what is hurting and what fixing it costs.

What you do alone is free and reversible: read, judge, write the verdict. Anything that costs money or changes something outside the workspace (a monitor, a placement test, a DNS record, a warm-up) is a proposal the user approves. The inbox does not have to be hosted by RouterGrowth: a Google Workspace or Microsoft 365 mailbox connected for warm-up is checked the same way.

## Before you start

- The core `routergrowth` skill in this plugin carries the connector's tools and the spending rules.
- Confirm the connector works with the free `get_workspace_balance`. If the RouterGrowth tools are missing, ask the user to connect RouterGrowth and approve a workspace.
- `email_inboxes` (free) lists the sending domains and inboxes. No inbox on a warm-up means there is nothing to watch yet: say so and stop. Setting up a domain, an inbox or a warm-up is a separate request, never a side effect of this skill.
- With tables on (`list_tables` answers), the state lives in the table `mailbox-health`, one row per inbox, keyed by the `inbox` field. `query_table_rows` on it gives yesterday's verdicts and the date of the last run. With tables off, keep the same rows in the chat and say once that the cap cannot be shared with other skills until tables are on (dashboard Settings, https://www.routergrowth.com/dashboard).
- The email tools here are operations: they take `{"input": {...}, "max_cost": "..."}` even when free. On a free one pass `"max_cost": "0"`.
- Thresholds below are defaults. If the user gives their own, use theirs and say which are in force.

## Steps

### 1. Read every inbox

`email_warmup_status` with `{"input": {}, "max_cost": "0"}` (free) returns every warm-up: `inbox_id`, `status`, `provider_status`, `emails_per_day`, `sent_today`, `ramp_up` and `spam_rate_14d`, a percentage: the share of the inbox's warm-up mail that landed in spam over the last 14 days.

For each inbox whose `spam_rate_14d` is 5 or more, or whose status is not `active`, call it again with `inbox_id` set to the address (free). That adds `health` (`grade`, `spf`, `dmarc`, `mx`, `domain_age_days`, `warmup_days`) and `last_14_days` with the daily counts. When the daily `inbox` and `spam` counts are all zero the breakdown is not available for that inbox: rely on `spam_rate_14d` and say so, do not read the zeros as a clean record.

An inbox in `email_inboxes` with no warm-up at all is listed as "not warming": it has no health reading.

### 2. Read every sending domain

One `email_domain_health` per sending domain, `{"input": {"domain": "getacme.com"}, "max_cost": "<quoted>"}`. It is a paid read: quote it once with `get_operation_pricing` and multiply by the number of domains. Keep `score`, `issues` and `warnings`. An `issues` entry (a missing or broken MX, SPF or DMARC record) is a fault. `no_dkim_found` in `warnings` only means the key is not on a common selector: ask the user which provider signs the mail before calling it a fault.

`email_blacklist_status` with an empty `input` (free) lists the domains and IPs the workspace monitors, each with `detections`, `impact` and `listed_on`. For a listed domain, call it with `domain` to get the recent daily checks.

A sending domain with no monitor has no blacklist reading. Do not add one yourself: it is a 30-day charge that renews. List the unmonitored domains under "Your decisions" with the price from `get_operation_pricing` on `email_blacklist_monitor_add`.

### 3. Read what bounced

`list_workspace_events` (free) with `types: ["email.bounced", "email.complained"]` and `since` set to the last run (24 hours ago on the first run). Page with the cursor until `has_more` is false, and keep `next_after` in the briefing for tomorrow. Group by `inbox_id`:

- hard bounces: `email.bounced` with `type: Permanent`. `Transient` and `Undetermined` bounces are not counted.
- complaints: `email.complained`

Do not work out a bounce rate from `email.delivered` events: they include the inbox's warm-up mail, so the rate would look better than it is. Use the number of cold emails the inbox sent since the last run when the campaign table or the user gives it; otherwise judge on the count.

These events cover inboxes RouterGrowth hosts. For a mailbox hosted elsewhere the bounce reading is "not available here".

### 4. Give each inbox a verdict

Take the worst that applies.

| Verdict | When | Cold sends today |
| --- | --- | --- |
| `healthy` | spam rate under 5, warm-up active, no fault on its domain | up to the warm-up volume (`emails_per_day`) |
| `watch` | spam rate 5 to 20 | yesterday's cap, never raised |
| `at_risk` | spam rate over 20; or any spam complaint since the last run; or hard bounces above 5% of the cold emails it sent since the last run (3 or more hard bounces when the number sent is not known); or a fault in `issues` on its domain; or its domain listed with an `impact` other than `none` or `low` | 0: the inbox rests |
| `retire` | `at_risk` on spam rate above 35 for 14 days running (the row's `since` date) | 0, and propose replacing the inbox |
| `not_protected` | the warm-up is paused, stopped, unpaid or lost by the network (`status` or `provider_status` not `active`), or the inbox has none | 0 new first touches; replies in open threads still go |

A domain fault or listing applies to every inbox on that domain. A resting inbox keeps its warm-up running: the warm-up is what repairs its reputation. Never pause or stop a warm-up because the spam rate is high.

An inbox goes back from `at_risk` to `watch` only when the cause is gone: spam rate at 20 or under, the DNS fault fixed, the listing cleared, and no new complaint for 7 days. It goes back to `healthy` under 5. On the way back up, the cap restarts at 5 a day and grows by a fifth each day it stays clean, up to the warm-up volume.

### 5. Write the verdicts

`upsert_table_rows` (free) with `table: "mailbox-health"`, `key: "field:inbox"` and one row per inbox. The first write creates the table: pass `description: "Daily deliverability verdict and cold-send cap per inbox"` then.

```
{"inbox": "alex@getacme.com", "domain": "getacme.com", "status": "at_risk",
 "cold_cap": 0, "spam_rate_14d": 22, "reason": "spam rate 22% over 14 days",
 "since": "2026-12-15", "checked_on": "2026-12-15"}
```

`since` is the day the current verdict started: keep yesterday's value when the verdict has not changed. `cold_cap` is the number of cold emails the inbox may send today.

This row is the handling. The core `routergrowth` skill's sending rules, which every skill in this plugin that sends email follows (`sdr-daily`, `email-list-pipeline`, `intent-messaging`, `hiring-signal-leads`), read `mailbox-health` before a send and do not send cold email from an inbox past its `cold_cap`. Nothing else enforces it: a send made from another tool, or by an agent that does not read the table, still goes out. Say that once, the first time an inbox rests.

### 6. Name what is hurting and the fix

For each inbox that is not `healthy`, one line with the cause and the fix. The fixes you may propose, each with its price from `get_operation_pricing` and only run after a yes:

- **DNS fault**: the record to add or correct, as `email_domain_health` and `email_domain` describe it. On a domain registered through RouterGrowth, `domain_dns` writes it; elsewhere the user sets it at their DNS provider.
- **Blacklist listing**: name the lists in `listed_on`. Each list has its own removal request, which the user files on that list's site after fixing the cause. Do not file anything.
- **High spam rate, cause unknown**: a placement test shows where real copy lands and why. `email_placement_test` with `{"method": "inbox", "inbox_id": "<a warming inbox>", "subject": "<the campaign's first subject>", "body": "<its first email>"}` sends the email to seed mailboxes from that inbox; `{"method": "seed_list", "from_email": "<address>"}` returns a `seed_list` and a `tracking_code` for the user to send to from any other tool. Results take about 15 minutes: read them with `email_placement_results` and the `test_id` (free) later in the run or on the next one. Keep the split by provider, `authentication`, the `content` grade and `recommendations`.
- **No blacklist reading**: `email_blacklist_monitor_add` with `{"domain": "<domain>"}`.
- **Warm-up not running**: `email_warmup_resume`. It may charge a new 30-day period.
- **Retire**: stop cold sends from the inbox for good and warm a replacement on a fresh domain. Starting that is the user's request to make.

At most one placement test a week per domain unless the user asks for more: it answers "why", not "how is it today".

### 7. Briefing

```
Deliverability watch, <date>

Inboxes: <n> healthy, <n> watch, <n> at risk, <n> retire, <n> not protected
Cold capacity today: <sum of cold_cap> emails across <n> inboxes (yesterday <sum>)

At risk (resting, warm-up still on)
  - <inbox>: <reason>, since <date>. Fix: <fix>
Watch
  - <inbox>: spam rate <x>% (<up or down> from <y>%)
Domains
  - <domain>: score <n>, <issues or "no issue">; blacklists: <"not listed on <n> lists" or the lists, or "not monitored">
Bounces and complaints since <last run>: <n> hard bounces, <n> complaints
Not available: <readings you could not get, and why>

Your decisions
  1. <fix>, <price>
  2. ...

Charged this run: $<total> across <n> calls (from list_runs)
```

Then stop. Do not start a fix that was not approved.

## Rules

- Free reads, the domain health lookups and the table write are the whole of an unattended run. Everything else waits for the user.
- Check the price with `get_operation_pricing` before the first paid call of a kind, and `max_cost` on every paid call. Stop and ask before a run likely above about $1.
- Never pause, stop, start or resize a warm-up, add or remove a monitor, run a placement test or write DNS without the user's yes in this session.
- Never raise a cap above the warm-up volume, and never raise the cap of an inbox on `watch`.
- A reading you could not get is "not available", never "fine". Never present simulated (sandbox) output as real data.
- This skill sends no email to prospects. The only email it can cause is a placement test the user approved, which goes to seed mailboxes.
- If a tool misbehaves, tell the user. Offer to report it to RouterGrowth and call `submit_feedback` only if they say yes.

## Scheduling

This skill is built to run each weekday morning before the sending skill. The scheduled run does steps 1 to 5 and leaves the briefing: it reads, judges and writes the caps, and proposes the rest. A run that finds an inbox newly `at_risk` says so on the first line.
