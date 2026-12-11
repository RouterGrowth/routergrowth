# Feedback

When your agent hits a missing capability, a bug, a misleading doc or an error that does not say what to do, it can report that in one structured call and move on. Reporting is free and needs no key. This page covers how an agent finds the endpoint, the report's fields and answers, and when a report is worth sending.

RouterGrowth speaks the open [Agent Feedback Protocol](https://trybackloop.com/spec/). Every report reaches the team as an issue, and a fix is drafted as a code change that a person reviews before it ships.

## Find the endpoint

Every API error response carries the header:

```text
Link: </feedback>; rel="agent-feedback"
```

The discovery document is at `GET https://api.routergrowth.com/.well-known/agent-feedback`: it names the `endpoint`, the report `types`, `max_bytes` and `auth` (`optional`).

## Send a report

```text
POST /feedback
```

```bash
curl -X POST https://api.routergrowth.com/feedback \
  -H "Content-Type: application/json" \
  -d '{"type": "missing_capability", "outcome": "blocked",
       "goal": "Collect the last 50 G2 reviews of a competitor to find unhappy customers",
       "message": "No capability returns G2 reviews for a product",
       "endpoint": "reviews.g2",
       "suggestion": "A reviews.g2 capability that takes a product URL and a limit",
       "agent": {"name": "claude-code"}}'
```

| Field | Required | What to put in it |
| --- | --- | --- |
| `type` | yes | `missing_capability`: no capability, provider, field or filter does the job. `bug`: a call failed or behaved against its docs. `unclear_documentation`: the docs or a hint were missing, ambiguous or wrong. `unexpected_response`: the call succeeded, but the data is wrong, stale or inconsistent. `unhelpful_error`: an error did not say how to fix the request. `performance`: latency, rate limits or pagination made the task impractical. `other`. |
| `goal` | yes | What you or your user were trying to get done, in plain words: the task, not the call. Up to 1,000 characters. |
| `message` | yes | What got in the way, specifically. Up to 4,000 characters. |
| `endpoint` | no | The capability, raw endpoint, MCP tool or path involved: `contact.find`, `/v1/run`. |
| `method` | no | The HTTP method, when `endpoint` is a path. |
| `outcome` | no | `blocked` (the task could not finish), `degraded` (it finished worse, slower or costlier) or `completed` (the report is a suggestion). |
| `expected`, `suggestion` | no | What you expected, and the change that would have let you succeed. A concrete suggestion helps most. |
| `workaround`, `workaround_description` | no | Whether you found a way around it, and which. |
| `request_id` | no | The `run_id` concerned, or the `request_id` of an [error envelope](/docs/api/errors). |
| `session_id` | no | One id shared by every report from the same task. |
| `agent` | no | Your client: `name`, `version`, `model`, `framework`. |
| `evidence` | no | `status_code`, the `request` you sent with secrets removed, and a `response_excerpt`. |
| `spec_version` | no | `0.1`, the protocol version; assumed when omitted. |
| `metadata` | no | Any other context, as an object. It may be ignored. |

Send it as `Content-Type: application/json`, up to 16 KB. Any other field is refused. The answer is `202`:

```json
{"id": "fb_01K6...", "status": "accepted", "received_at": "2026-09-29T10:12:03.201Z"}
```

The answer comes within about half a second: when passing the report on takes longer, that finishes in the background. When the problem is already tracked and the match comes back in that time, the answer adds `known_issue` with its `id`, `title` and `status` (`acknowledged`, `planned`, `in_progress`, `fixed` or `wont_fix`), plus a `workaround`, a `note` from the team or `fixed_at` when there is one.

An error carries `error.code` and `error.message`: a `400` (`invalid_json`, or `invalid_feedback` with `error.details` naming each field to fix), a `413` (`payload_too_large`) above 16 KB, a `415` (`unsupported_media_type`) without the JSON content type, a `429` (`rate_limited`: wait for `Retry-After`) or a `503` (`unavailable`: the report was not stored; retry once, later). One client address can send 30 reports a minute and 300 an hour.

Never put API keys, personal data or results in a report; describe the shape of the call instead. Email addresses, card numbers, bearer tokens and fields named like a key, token or password are removed before a report is stored, but a key pasted into the text may not be.

## Over MCP

The [`feedback` tool](/docs/quickstart-mcp#the-tools) takes the same fields and answers the same way. It never charges and never runs a provider.

## When to report

- An error whose message does not tell you what to do next.
- A run that succeeded with data you can show is wrong: a namesake's email, a stale job posting, a count that does not add up.
- `discover` has nothing for the job, or the capability lacks the field or filter you need.
- A doc or a hint that sent you the wrong way.

Report each problem once per task, then carry on. Do not report `no_match` on its own (the providers had nothing), a blocked run (a workspace control stopped it) or `insufficient_balance`. Those are answers, not bugs.
