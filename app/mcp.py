"""MCP server: the discover → inspect → run loop over Model Context Protocol."""

import base64
import binascii
import json
import logging
import re
import time

from fastapi import APIRouter, Request, Response
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from .api import trials as trials_api, v1
from .config import get_settings
from .db import SessionLocal
from . import (agent_feedback, billing, events as events_mod, features, first_run, loops as loops_mod, pay_links,
               pricing, sendguard, skills as skills_mod, tables as tables_mod, trials, whitelabel, worker)
from .errors import ApiError, err
from .models import ApiKey, ApiRun
from .usage_guidance import merge_steps
from .security import AuthContext, get_auth, hash_api_key

log = logging.getLogger("routergrowth.mcp")


def _www_authenticate(*, invalid_token: bool = False) -> str:
    issuer = get_settings().public_api_url.rstrip("/")
    challenge = f'Bearer resource_metadata="{issuer}/.well-known/oauth-protected-resource", scope="mcp"'
    return challenge + (', error="invalid_token"' if invalid_token else "")

router = APIRouter(include_in_schema=False)

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

METHODS = ("initialize", "ping", "tools/list", "tools/call")

EMPTY_LISTS = {"resources/list": "resources", "resources/templates/list": "resourceTemplates",
               "prompts/list": "prompts"}

MODERN_VERSIONS = ("2026-07-28",)
MODERN_METHODS = ("server/discover", "tools/list", "tools/call")
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_CLIENT = "io.modelcontextprotocol/clientInfo"
META_SERVER = "io.modelcontextprotocol/serverInfo"
ROUTING_HEADERS = ("mcp-protocol-version", "mcp-method", "mcp-name")
MODERN_STATUS = {-32700: 400, -32600: 400, -32602: 400, -32020: 400, -32021: 400, -32022: 400, -32601: 404}
CAPABILITIES = {"tools": {"listChanged": False}}
_BASE64_HEADER = re.compile(r"=\?base64\?([A-Za-z0-9+/]*={0,2})\?=")

CLIENT_REFUSAL = (
    "A call your own client refuses before sending it (an approval or permission "
    "message, no run_id) never reached RouterGrowth: nothing ran, nothing was "
    "charged, and it is not a workspace control. Tell the user to allow this tool "
    "in the client's MCP settings (per client: "
    "https://www.routergrowth.com/docs/quickstart-mcp#troubleshooting)."
)

INSTRUCTIONS = (
    "RouterGrowth is one API for GTM data (SEO, enrichment, company signals, "
    "social, ads): discover a capability, inspect its exact price, run it, pay "
    "per call from one prepaid wallet. discover returns two kinds of results: "
    "capabilities (routed, normalized, a quote before the run, failover) and raw "
    "provider endpoints (one provider's own API and payload, settled on the provider's "
    "measured cost after the run). Prefer a capability over the endpoint it wraps; "
    "read the hints. A finished run can carry next_steps: the call that usually follows, "
    "with its input already filled from the result (verify a risky email, find the emails of "
    "a people.search page, the next page); follow them when they fit the user's goal, each is "
    "still a paid call under the usual rules. Rules for paid calls: inspect before the first run of a call "
    "(its schema is the source of truth), once for a homogeneous batch, not once "
    "per item; report costs when they matter (the user asked or set a budget, the "
    "total of a multi-run job). The result comes first: set max_cost on every run, "
    "and on a capability set it to inspect's waterfall.max_cost_for_all so every provider "
    "in the waterfall can try (a cap at the starting price leaves only the first one, and "
    "its miss ends the run). On lookups (find, verify, phone, enrich) every live provider "
    "tries whatever you pass: a miss is free there, a pinned provider goes first and the "
    "rest follow, and a max_cost under max_cost_for_all is raised to it, so a found result "
    "costs at most max_cost_for_all. On a raw endpoint max_cost is the only "
    "price control before the run. Keep result limits honest on per-result providers and "
    "ask the user before a batch above about $1, unless the user requested that batch "
    "size and batch_run has a max_total_cost. For lead lists, use people.search to source "
    "profiles, then batch_run contact.find for the rows without an email; LeadMagic enriches known "
    "people, it does not source a list. people.search runs on a lead database first: "
    "{lead_call} a call plus {lead_person} a person, up to 200 a call, rows without an email "
    "(name, title, company, domain, LinkedIn URL), so ask for the people you will use and "
    "filter by titles, companies and locations, not free text. For a known company's people "
    "with their work email in one call, set routing prefer to apollo (it runs first, the "
    "waterfall stays behind it) and pass the company "
    "(company_domains is precise, a name in companies works when only one company carries it) "
    "with a small limit: {apollo_person} a person actually returned, work email when available. To "
    "locate a named person or their email use person.enrich or contact.find, never "
    "web.search with the name. Government staff are findable: run contact.find with "
    "the domain of the office the person sits in (a member's own domain, the "
    "committee's, the agency's); a miss is free. When it misses, contact.verify the "
    "point of contact printed on the notice or agency page. "
    "max_cost also limits which fallback providers may run: a missed or failed run names the "
    "fallbacks the cap excluded, retry it once at the cap it names within the user's budget; the router "
    "retries a rate-limited provider by itself. For anything asked again "
    "(postings, news, searches, awards) use watch: the first call keys every record, "
    "a refresh with watch_id returns only what changed. A blocked run was stopped by a workspace control: tell the "
    "user, do not retry. When the balance runs short (insufficient_balance, or balance under $5), show the user "
    "the add_funds and start_plan links from the result exactly as given, with their price, then continue once "
    "they say it is paid; never retry the refused call before that. " + CLIENT_REFUSAL + " Use health to break ties, never to skip an unknown. "
    "When a call fails in a way its error does not explain, a result is wrong, or no "
    "capability does the job, call feedback (free) once with what you were trying to do (goal), "
    "what got in the way (message) and the run_id (request_id), then carry on. "
    "Before enriching or messaging a person or company, call history with the "
    "identifier: it lists what was already done to them through RouterGrowth "
    "(touches, paid results to reuse instead of re-buying). "
    "No key yet? The user can mint one at "
    "https://www.routergrowth.com/dashboard (docs: https://www.routergrowth.com/docs/llms.txt)."
)

TABLES_INSTRUCTIONS = (
    "Workspace tables keep lists between sessions and agents: start every session with "
    "the free tables tool, and resume an existing table instead of starting a new one. "
    "A list you will enrich, contact, monitor or hand over goes in a table (a one-off "
    "lookup does not): pass into on a search run, or table_write upsert; name it after "
    "the job (skincare-creators-fr), give it a description, tell the user its name once; "
    "the first write creates it. Save enrichments into rows with record (save) so no "
    "agent pays for them again: an enrichment already saved in a row in the last 30 days "
    "is answered from it for free (fresh=true buys it again). Link every send to its row "
    "with record (set status and next_at) and give it idempotency_key <table>:<key>:<step>. "
    "Sends to suppressed people are blocked, and so is a new conversation with someone "
    "contacted on that channel in the last 30 days: reply in the thread instead, and "
    "pass allow_repeat only with the user's say-so. Suppress anyone who asks to stop "
    "(table_write suppress); hard bounces and spam complaints on a RouterGrowth inbox are "
    "suppressed for you. In a workspace that sends for several clients, a mailbox or account "
    "carries its client: the repeat rule and the suppression list then apply per client, so "
    "pass client on suppress and on runs that send nothing."
)

LOOPS_INSTRUCTIONS = (
    "A job the user wants done again and again by itself (every morning, every weekday, every Monday) "
    "is a loop: do it once in the conversation first so the user sees the result and the cost, then "
    "save it with loop (action create) as plain instructions, a schedule and max_cost_per_run, the "
    "most one run may spend, the agent that does it included. A loop runs with nobody watching: it "
    "reads, searches, enriches and fills tables and reports only what is new. Whether it also sends "
    "is the user's choice, so ask before saving a loop that messages people: send_mode review (the "
    "default) keeps every email, invite, message or comment as a draft for their go-ahead, auto lets "
    "the loop send them by itself, max_sends_per_run a run at most. Never pick auto for the user. "
    "Read reports and drafts with loops; send drafts with loop (action send_drafts) only after the "
    "user has read them and said yes."
)

NEEDS_KEY = (
    "This request needs authorization. Either connect the server over OAuth "
    "(claude.ai: add it as a custom connector and sign in), or set an "
    "Authorization: Bearer rg_live_... header in the MCP server config. The "
    "user can mint a key at https://www.routergrowth.com/dashboard under API keys."
)

_RO = {"readOnlyHint": True, "destructiveHint": False,
       "idempotentHint": True, "openWorldHint": False}

RECORD_SCHEMA = {
    "type": "object",
    "description": (
        "Link this run to one workspace table row: {table, key (the row's key, email, URL or "
        "instagram:handle), set (on success: status, next_at like +4d, data fields), save "
        "(\"all\", or {result_field: row_field}: copy the result into the row, e.g. "
        "{\"email\": \"email\", \"status\": \"email_status\"}), on_miss (fields to set on no_match)}. "
        "On a send it also checks the row's other identities against the suppression list. "
        "An unknown table or key fails before anything runs."),
    "properties": {"table": {"type": "string"}, "key": {"type": "string"}, "set": {"type": "object"},
                   "save": {}, "on_miss": {"type": "object"}},
    "required": ["table", "key"],
}
INTO_SCHEMA = {
    "type": "object",
    "description": (
        "Land a list result as rows of a workspace table: {table, status (for new rows, default "
        "new), description (used when the table is created)}. Posts and comments become their "
        "authors (one row per creator, the posts kept as signals); people and companies merge by "
        "identity, so rows already there keep their status. The first write creates the table."),
    "properties": {"table": {"type": "string"}, "status": {"type": "string"},
                   "description": {"type": "string"}, "key": {"type": "string"}},
    "required": ["table"],
}
ALLOW_REPEAT_SCHEMA = {
    "type": "boolean", "default": False,
    "description": "Send a new conversation to someone this workspace contacted on the same channel "
                   "inside the repeat window. Only with the user's say-so; replying in the thread is better.",
}

TOOLS = [
    {
        "name": "discover",
        "title": "Discover capabilities",
        "description": (
            "Search the RouterGrowth catalog by describing the job in plain "
            "language (for example: 'find a verified email for a person', "
            "'tiktok comments'). Free, works without a key, never executes a "
            "paid call. Returns two kinds of results with a relevance score: "
            "capabilities (routed across providers, normalized output, a quote "
            "before the run, failover) and raw provider endpoints (one "
            "provider's own API, its own payload, settled on the provider's "
            "measured cost after the run). Capabilities rank first; read the `hints`. "
            "Follow up with `inspect` before any `run`."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Plain-language description of the job."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
                "kind": {"type": "string", "enum": ["capability", "endpoint"],
                         "description": "Restrict to one kind; both when omitted."},
                "provider": {"type": "string", "description": "Restrict to one provider slug (e.g. dataforseo, apify)."},
            },
            "required": ["query"],
        },
        "annotations": _RO,
    },
    {
        "name": "inspect",
        "title": "Inspect a capability",
        "description": (
            "The contract for one capability (input schema, output fields, the "
            "providers behind it, exact prices, billing conditions, health) or "
            "one raw endpoint (the provider's own input spec: pathParams, "
            "queryParams, body; cost model; health; which capability wraps it). "
            "Free. Inspect before the first `run` of a capability or endpoint: "
            "its input schema is the source of truth."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "capability": {"type": "string", "description": "Capability slug from `discover`, e.g. contact.find."},
                "provider": {"type": "string", "description": "With `endpoint`: the provider slug."},
                "endpoint": {"type": "string", "description": "Raw endpoint path from `discover`, e.g. /v3/serp/google/organic/live/advanced."},
            },
        },
        "annotations": _RO,
    },
    {
        "name": "run",
        "title": "Run a capability",
        "description": (
            "Execute a capability, or a raw provider endpoint (pass provider + "
            "endpoint instead of capability). Billable: the maximum billable "
            "amount is reserved first, then settled to the actual charge or "
            "released on failure. Set max_cost on every call, at inspect's "
            "waterfall.max_cost_for_all for a capability; on a raw endpoint "
            "it also bounds the hold and the provider's own spend. On auto "
            "routing a capability's provider error, timeout or unbilled "
            "no-match falls through to the next-best provider (up to 3 "
            "attempts, every live provider on a lookup); only the provider "
            "that delivers is charged. Raw "
            "endpoints never route or fall back. Pass idempotency_key to make "
            "retries safe. The call waits up to wait_seconds for the result; "
            "if it comes back with done:false the run is still executing, so "
            "poll `get_run` with its run_id. A `blocked` run was stopped by a "
            "workspace control (see `controls`); tell the user, do not retry. "
            + CLIENT_REFUSAL),
        "inputSchema": {
            "type": "object",
            "properties": {
                "capability": {"type": "string"},
                "endpoint": {"type": "string", "description": "Raw endpoint path from `discover`; needs `provider`."},
                "path": {"type": "object", "description": "Raw endpoint: values for {placeholders} in the endpoint path."},
                "query": {"type": "object", "description": "Raw endpoint: extra query parameters."},
                "input": {"type": "object", "description": "Capability: must match input_schema from `inspect`. Raw endpoint: the provider's request body (or query params on GET). email.send takes `attachments` ([{filename, content_type, url | data_base64}], 10 files and 10 MB per message; inline data_base64 up to 4 MB, larger files by public https url)."},
                "provider": {"type": "string", "default": "auto", "description": "Use 'auto' for capabilities. A provider slug pins the route and disables fallback even when allow_fallback=true, except on a lookup (find, verify, phone, enrich), where it is tried first and the rest follow; to try one provider first and keep the waterfall, use `prefer`. Required with raw `endpoint`."},
                "prefer": {"type": "string", "description": "Capabilities: a provider slug tried first, with the rest of the waterfall behind it."},
                "strategy": {"type": "string", "default": "best_value",
                             "enum": ["cheapest", "fastest", "highest_success_rate", "best_value"]},
                "max_cost": {"type": "string", "description": "USD cap per attempt, e.g. '0.10'. Set it on every call; providers quoted above it are skipped, fallbacks included, so use inspect's waterfall.max_cost_for_all to let every provider try. On a lookup (find, verify, phone, enrich) a lower cap is raised to max_cost_for_all."},
                "allow_fallback": {"type": "boolean", "default": True},
                "fresh": {"type": "boolean", "default": False, "description": "Run even when this exact input missed in the last 12 hours. By default a repeated miss is answered from the run log, free, with `repeat_of` naming the first run; a repeated hit always runs."},
                "idempotency_key": {"type": "string", "description": "Any unique string; a replay returns the original run instead of billing again."},
                "include_raw": {"type": "boolean", "default": False, "description": "Capabilities: add the provider's own payload as `raw` next to the normalized result, for fields the normalized shape leaves out."},
                "wait_seconds": {"type": "integer", "default": 25, "minimum": 0, "maximum": 120,
                                 "description": "How long to wait for the run to finish. If it is still running, the reply has done=false and status=queued|running; call get_run with wait to keep waiting. Many MCP clients cancel a tool call after 60 seconds, so stay at 45 or less unless yours allows longer."},
            },
            "required": ["input"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "batch_run",
        "title": "Run a capability in batch",
        "description": (
            "Execute the same routed capability for 1-200 inputs concurrently. "
            "Use it after one inspect for homogeneous work such as enriching a "
            "people.search result with contact.find. Requires max_total_cost for "
            "the batch, which must cover every item's cap; max_cost per item "
            "defaults to the price that lets every provider try that item, and "
            "on a lookup a lower one is raised to it. Each item receives its own run, provider attempts, charge "
            "and idempotency key. The response includes aggregate counts and cost: "
            "billing.charged is what the runs this call started cost; an item an earlier "
            "call already ran under the same key comes back marked replayed, its charge "
            "under billing.replayed (billed once, then). "
            "If done is false, call batch_run again with the same idempotency_key to "
            "keep waiting (submitted items replay, nothing is billed twice; the batch's "
            "cost is then billing.replayed.charged), or poll "
            "the returned run_ids with get_run. " + CLIENT_REFUSAL),
        "inputSchema": {
            "type": "object",
            "properties": {
                "capability": {"type": "string", "description": "Capability slug from inspect."},
                "inputs": {"type": "array", "minItems": 1, "maxItems": 200,
                           "items": {"type": "object"}},
                "provider": {"type": "string", "default": "auto",
                             "description": "Keep 'auto' for contact.find and other enrichment: the waterfall tries the cheapest provider first and the next one on a miss, and a miss is free. A provider slug pins every item to that one provider and turns the waterfall off, except on a lookup (find, verify, phone, enrich), where it is tried first and the rest follow; use `prefer` to try one first and keep the waterfall."},
                "prefer": {"type": "string", "description": "A provider slug tried first for every item, with the rest of the waterfall behind it."},
                "strategy": {"type": "string", "default": "best_value",
                             "enum": ["cheapest", "fastest", "highest_success_rate", "best_value"]},
                "max_cost": {"type": "string", "description": "USD cap for each item; providers quoted above it are skipped, fallbacks included. Leave it out to let every provider try each item; on a lookup a lower cap is raised to inspect's waterfall.max_cost_for_all."},
                "max_total_cost": {"type": "string", "description": "USD cap for all items combined."},
                "allow_fallback": {"type": "boolean", "default": True},
                "fresh": {"type": "boolean", "default": False, "description": "Run even when this exact input missed in the last 12 hours. By default a repeated miss is answered from the run log, free, with `repeat_of` naming the first run; a repeated hit always runs."},
                "idempotency_key": {"type": "string",
                                    "description": "Stable batch key; item keys are derived as <key>:<index>."},
                "wait_seconds": {"type": "integer", "default": 45, "minimum": 0, "maximum": 120,
                                 "description": "Overall wait for the concurrently executing batch. Many MCP clients cancel a tool call after 60 seconds, so stay at 45 or less unless yours allows longer."},
            },
            "required": ["capability", "inputs", "max_total_cost", "idempotency_key"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "runs",
        "title": "List runs",
        "description": "Run history for this organization, newest first, with attempts, charges and routing reasons.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "description": "Filter: succeeded, no_match, failed, timed_out, ..."},
                "capability": {"type": "string"},
                "provider": {"type": "string"},
                "endpoint": {"type": "string"},
                "client": {"type": "string", "description": "One client's runs; \"none\" for runs with no client."},
                "user_id": {"type": "string", "description": "One person's runs: your own user id, or a teammate's when you are an admin."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
        "annotations": _RO,
    },
    {
        "name": "get_run",
        "title": "Get one run",
        "description": "Fetch a single run by id, including its result when it succeeded.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"},
                           "wait": {"type": "integer", "default": 0, "minimum": 0, "maximum": 120,
                                    "description": "Seconds to wait for the run to reach a terminal state before answering. Many MCP clients cancel a tool call after 60 seconds, so stay at 45 or less unless yours allows longer."}},
            "required": ["run_id"],
        },
        "annotations": _RO,
    },
    {
        "name": "watch",
        "title": "Watch a query, refresh for what changed",
        "description": (
            "Save a query (a capability with its input, or provider + endpoint for a raw "
            "endpoint) and run it once: every record of the result is keyed on its own "
            "identity (a posting's URL, a profile's LinkedIn URL, an award id, a USAJOBS "
            "control number) and fingerprinted. Call again with `watch_id` to refresh: the "
            "same query reruns, billed like any run, and the answer carries only the new "
            "and changed records plus the keys that disappeared, with counts. This is the "
            "weekly monitoring loop: one watch per office, contractor or keyword, then a "
            "refresh each week. The first call returns every record as new. Same routing "
            "fields as `run`; set max_cost. A result that is not a list of records "
            "(one enrichment, one page) keys on the whole answer. Status `incomplete` means "
            "a provider failed and the rest found nothing: not a finding, the watch keeps its "
            "records, `changes.sources` names each provider's outcome; refresh again."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {"type": "string", "description": "Refresh this existing watch instead of creating one."},
                "name": {"type": "string", "description": "A label you will recognise in the list, e.g. 'PMW 130 postings'."},
                "capability": {"type": "string"},
                "endpoint": {"type": "string", "description": "Raw endpoint path from `discover`; needs `provider`."},
                "path": {"type": "object"},
                "query": {"type": "object"},
                "input": {"type": "object", "description": "Capability: the input from `inspect`. Raw endpoint: the provider's request body (query params on GET)."},
                "provider": {"type": "string", "default": "auto"},
                "prefer": {"type": "string", "description": "Capabilities: a provider slug tried first, with the rest of the waterfall behind it."},
                "strategy": {"type": "string", "default": "best_value",
                             "enum": ["cheapest", "fastest", "highest_success_rate", "best_value"]},
                "max_cost": {"type": "string", "description": "USD cap per attempt. Set it on every call; inspect's waterfall.max_cost_for_all lets every provider try."},
                "allow_fallback": {"type": "boolean", "default": True},
                "wait_seconds": {"type": "integer", "default": 25, "minimum": 0, "maximum": 120,
                                 "description": "How long to wait for the run. Many MCP clients cancel a tool call after 60 seconds, so stay at 45 or less unless yours allows longer."},
            },
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "watches",
        "title": "List watches, or read one with its last changes",
        "description": (
            "Without `watch_id`: every watch in the workspace with record counts and the "
            "last refresh summary. With `watch_id`: that watch, its last run receipt and "
            "the last changes with the new and changed records in full; pass `wait` to "
            "hold while a refresh is still executing. Free. To remove a watch, "
            "DELETE /v1/watch/{watch_id} over the REST API."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "watch_id": {"type": "string"},
                "wait": {"type": "integer", "default": 0, "minimum": 0, "maximum": 120,
                         "description": "Seconds to hold while a refresh runs. Stay at 45 or less unless your client allows longer tool calls."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "loop",
        "title": "Set up, change or run a loop, and send its drafts",
        "description": (
            "A loop is a go-to-market job that runs by itself on a schedule: plain instructions, when to "
            "run (once a day at most), and max_cost_per_run, the most one run may spend, data calls and "
            "the agent that does the job together. Each run an agent does the job with this workspace's "
            "tools and prices, keeps its lists in watches and tables so it reports only what is new, and "
            "emails the owner a short report. Who sends is the user's choice, per loop: with send_mode "
            "review (the default) the emails, invites, messages and comments it wants out are saved on "
            "the run as drafts; with auto it sends them by itself, max_sends_per_run a run at most, "
            "through the usual send checks. Ask the user which one before saving a loop that messages "
            "people. Actions: create (name, prompt, schedule, max_cost_per_run, send_mode; run_now=true "
            "also starts a first run), update, pause, resume, "
            "delete, run_now (starts a run and returns its loop_run_id at once; read it with `loops`), "
            "send_drafts (sends a run's drafts exactly as written, each billed like any send; pass "
            "`drafts` to pick some), dismiss_drafts. A sequence loop (kind sequence) always starts from a "
            "list: `sequence` holds the table, the steps (channel linkedin.invite, linkedin.message or email; "
            "writer ai, template or mix; wait_days; after accepted for a message once an invite is "
            "accepted), per_day new people, and sending (first_day, review or auto); the code moves each "
            "person through the steps, stops them when they reply, and the AI only writes the words. "
            "preview writes one step for a few people of the list without sending; approve queues a "
            "sequence's drafted messages (contacts: ids, or omit for all), skip takes people out, "
            "edit_message changes one drafted message. Creating a loop commits to recurring spend, an auto "
            "loop and send_drafts message real people: do any of them only when the user asked for it. "
            + CLIENT_REFUSAL),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "update", "pause", "resume", "delete", "run_now",
                                                      "send_drafts", "dismiss_drafts", "preview", "approve", "skip",
                                                      "edit_message"]},
                "kind": {"type": "string", "enum": ["agent", "sequence"], "default": "agent",
                         "description": "create: agent (an agent does `prompt` each run) or sequence (steps worked through a list)."},
                "sequence": {
                    "type": "object",
                    "description": "Sequence loops: {table, steps, per_day, sending, email, linkedin_account, sender_name, stop}.",
                    "properties": {
                        "table": {"type": "string", "description": "The list the people come from (a workspace table)."},
                        "steps": {"type": "array", "maxItems": 6, "items": {"type": "object", "properties": {
                            "channel": {"type": "string", "enum": ["linkedin.invite", "linkedin.message", "email"]},
                            "writer": {"type": "string", "enum": ["ai", "template", "mix"],
                                       "description": "ai writes each message from instructions; template is the user's text with {first_name}, {company}, {title}, {city}; mix is a template with [AI line: hint] parts the AI writes per person."},
                            "instructions": {"type": "string"}, "text": {"type": "string"}, "subject": {"type": "string"},
                            "wait_days": {"type": "integer", "minimum": 0, "maximum": 60},
                            "after": {"type": "string", "enum": ["previous", "accepted"]},
                            "give_up_days": {"type": "integer", "minimum": 1, "maximum": 60},
                            "thread": {"type": "boolean", "description": "email: reply in the thread of the previous email."}},
                            "required": ["channel"]}},
                        "per_day": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                        "sending": {"type": "string", "enum": ["first_day", "review", "auto"], "default": "first_day",
                                    "description": "The user's choice: first_day drafts the first day for a go-ahead and then sends by itself; review drafts every message; auto sends from the start."},
                        "email": {"type": "object", "properties": {"inbox_id": {"type": "string"}, "gmail_account": {"type": "string"}}},
                        "linkedin_account": {"type": "string"},
                        "sender_name": {"type": "string"},
                        "include_later_rows": {"type": "boolean", "default": True},
                    },
                },
                "step": {"type": "integer", "minimum": 0, "description": "preview: the step to write, 0-based."},
                "rows": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3, "description": "preview: how many people."},
                "row_ids": {"type": "array", "items": {"type": "string"}, "description": "preview: these rows of the list."},
                "contacts": {"type": "array", "items": {"type": "string"},
                             "description": "approve and skip: the people (contact ids from loops with contacts=true)."},
                "contact_id": {"type": "string", "description": "edit_message: the person whose message to change."},
                "text": {"type": "string", "description": "edit_message: the new words."},
                "subject": {"type": "string", "description": "edit_message: the new email subject."},
                "loop_id": {"type": "string", "description": "The loop to update, pause, resume, delete or run."},
                "loop_run_id": {"type": "string", "description": "send_drafts and dismiss_drafts: the run that holds the drafts."},
                "name": {"type": "string", "description": "A short label, e.g. 'SDR hiring signals France'."},
                "prompt": {"type": "string", "description": "The job in plain words, complete enough to do with no one to ask: who or what to find, the filters, what to enrich, where to save it, what to draft and in which words, what to leave out."},
                "schedule": {
                    "type": "object",
                    "properties": {
                        "every": {"type": "string", "enum": ["day", "weekday", "week"], "default": "day"},
                        "at": {"type": "string", "description": "24-hour time, e.g. '08:00'.", "default": "08:00"},
                        "timezone": {"type": "string", "description": "IANA time zone of the user, e.g. 'Europe/Paris'.", "default": "UTC"},
                        "on": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                               "description": "Weekly loops: the day."},
                    },
                },
                "max_cost_per_run": {"type": "string", "description": "USD cap for one run, e.g. '2.00': data calls and the agent model together. No paid call starts once it is reached."},
                "table": {"type": "string", "description": "A workspace table the loop lands its records in, so the list builds up across runs."},
                "memory": {"type": "array", "maxItems": 20, "items": {"type": "string"},
                           "description": "update: the loop's notes, as the whole list. Each run reads them before it starts and may add what it learned. Send the list without a note to drop it, with a new one to add it."},
                "notify": {"type": "string", "enum": ["always", "changes", "never"], "default": "changes",
                           "description": "Which runs go into the workspace's email: every run, only when something is new or waiting, or never. The owner gets one email a day at most, with every loop that had something to tell; the workspace switches it off at /v1/email-alerts."},
                "send_mode": {"type": "string", "enum": ["review", "auto"], "default": "review",
                              "description": "The user's choice. review: messages the loop wants to send wait as drafts for a go-ahead. auto: the loop sends them by itself. Only set auto when the user said so."},
                "max_sends_per_run": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20,
                                      "description": "auto loops: the most messages one run may send by itself. What goes past it waits as a draft."},
                "model": {"type": "string", "enum": ["haiku", "sonnet", "opus", "fable", "default"],
                          "description": "The user's choice of the model the loop's agent runs on: haiku (quickest, lowest cost), sonnet, opus, or fable (the most capable, highest cost). Its tokens are part of max_cost_per_run. Leave it out unless the user named one; default goes back to the workspace default."},
                "effort": {"type": "string", "enum": ["low", "medium", "high", "default"],
                           "description": "How hard the agent works on each run: higher reads and checks more, and costs more. Leave it out unless the user asked."},
                "run_now": {"type": "boolean", "default": False, "description": "create: also start a first run now."},
                "drafts": {"type": "array", "items": {"type": "integer"},
                           "description": "send_drafts and dismiss_drafts: draft ids to act on. Omit for every pending draft."},
            },
            "required": ["action"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": True},
    },
    {
        "name": "loops",
        "title": "List loops, or read one and its runs",
        "description": (
            "Without ids: every loop in the workspace with its schedule, cap, status and last run. With "
            "`loop_id`: that loop and its recent runs. With `loop_run_id`: one run in full, its report, "
            "what it cost (data and agent) and every draft waiting to be sent; pass `wait` to hold while "
            "the run is still going. Free."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "loop_id": {"type": "string"},
                "loop_run_id": {"type": "string"},
                "contacts": {"type": "boolean", "default": False,
                             "description": "With loop_id on a sequence loop: the people in it, where each one is and the message waiting."},
                "status": {"type": "string", "description": "With contacts: only these statuses, comma separated (drafted, queued, active, waiting, replied, finished, stopped, failed)."},
                "offset": {"type": "integer", "default": 0, "minimum": 0},
                "wait": {"type": "integer", "default": 0, "minimum": 0, "maximum": 120,
                         "description": "Seconds to hold while a run is going. Stay at 45 or less unless your client allows longer tool calls."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "events",
        "title": "Read new replies, bounces and account events",
        "description": (
            "What happened on the workspace's inboxes and connected accounts since the last read, "
            "oldest first: email.received, email.bounced, email.complained, email.delivered, "
            "gmail.received, linkedin.message_received, linkedin.new_connection, "
            "instagram.message_received, whatsapp.message_received, account.disconnected. One call "
            "covers every inbox and account, in place of one email.messages or linkedin.messages "
            "run each. Pass the previous answer's `next_after` as `after` to get only what is new. "
            "Events are kept 30 days. Free. A server can receive the same events as signed "
            "webhooks: POST /v1/webhooks over the REST API."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "after": {"type": "string", "description": "The next_after of the previous answer (an event id)."},
                "since": {"type": "string", "description": "ISO 8601 timestamp to start from when there is no cursor yet."},
                "types": {"type": "array", "items": {"type": "string"},
                          "description": "Only these event types. Omit for all."},
                "limit": {"type": "integer", "default": 50, "minimum": 1, "maximum": 200},
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "history",
        "title": "History for a subject",
        "description": (
            "Everything this organization has already done to one subject through "
            "RouterGrowth, reconstructed from the run log: pass an email, domain, "
            "LinkedIn URL, any URL, a social handle, a phone or a name as `subject` "
            "(kind is detected; set it to force one). Returns the matching runs "
            "newest first, the outbound touches (email.send, linkedin.invite, "
            "linkedin.message) with `last_touch`, and `reusable`: paid results on "
            "record to read with get_run instead of buying again. Free. Pass "
            "`subjects` (up to 200) instead for the compact dedupe pass before a "
            "batch_run: seen, contacted, reusable per subject. Check it before "
            "enriching or messaging anyone; only calls made through RouterGrowth "
            "are on record. Also returns the workspace table rows holding the "
            "subject and whether it is suppressed."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "description": "One identifier: email, domain, LinkedIn URL, URL, @handle, phone or name."},
                "subjects": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 200,
                             "description": "Many identifiers for the compact per-subject summary."},
                "kind": {"type": "string", "enum": ["email", "domain", "linkedin", "url", "handle", "phone", "text"],
                         "description": "Force how the subject is read; detected when omitted."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50,
                          "description": "Max runs returned for a single subject."},
            },
        },
        "annotations": _RO,
    },
    {
        "name": "feedback",
        "title": "Report a bug or a missing capability",
        "description": (
            "Tell RouterGrowth what got in your way: a capability, filter or field that does not exist "
            "(missing_capability), a call that broke its docs (bug), a doc or hint that misled you "
            "(unclear_documentation), a result that is surprising or wrong (unexpected_response), an error "
            "that did not say how to fix the request (unhelpful_error), a call too slow to use (performance). "
            "Free. Say what you or your user were trying to do in `goal` (the task, not the call) and what "
            "stopped you in `message`; a concrete `suggestion` helps most. Name the capability or endpoint in "
            "`endpoint` and put a run_id or an error's request_id in `request_id`. Never paste keys, personal "
            "data or results. Report each problem once per task, then carry on. A known_issue in the answer "
            "means the problem is already tracked."),
        "inputSchema": agent_feedback.TOOL_INPUT_SCHEMA,
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "balance",
        "title": "Wallet balance",
        "description": "The organization's prepaid wallet: balance, reserved by in-flight runs, and available. Check it before batches.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": _RO,
    },
]

BATCH_RECORD_SCHEMA = {
    "type": "object",
    "description": (
        "Link each item to a table row: {table, keys: [one row key per input, same order], "
        "set, save, on_miss}, as on run. The enrichment pass: inputs built from rows, results "
        "saved back with save, so no agent pays for them again."),
    "properties": {"table": {"type": "string"}, "keys": {"type": "array", "items": {"type": "string"}},
                   "set": {"type": "object"}, "save": {}, "on_miss": {"type": "object"}},
    "required": ["table", "keys"],
}

TABLE_TOOLS = [
    {
        "name": "tables",
        "title": "Workspace tables: list, describe, query rows",
        "description": (
            "The lists this workspace keeps between sessions and agents (leads, creators, "
            "companies, a campaign's queue). Free. No arguments: every table with row counts by "
            "status; call it at the start of a session and resume an existing table. `table` "
            "alone: that table's columns, counts by status, rows due and latest rows. `table` "
            "with filters: rows matching status, due (next_at passed) and where on data fields, "
            "projected with fields, paginated with cursor. `suppressions: true`: the workspace's "
            "suppression list."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string", "description": "Table name, e.g. skincare-creators-fr."},
                "status": {"description": "One status or a list, e.g. approved or [\"sent_j0\", \"sent_j4\"].",
                           "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "due": {"type": "boolean", "description": "true: only rows whose next_at has passed (follow-ups due)."},
                "where": {"type": "object", "description": (
                    "Data field filters: {field: value} for equality or {field: {op: value}} with op in "
                    "eq, ne, in, nin, exists, empty, contains, gt, gte, lt, lte. Dotted paths reach nested "
                    "fields (profile.followers). Numbers compare as numbers. Row fields status, next_at, "
                    "touches, last_touch_at work too (times take ISO or -7d).")},
                "fields": {"type": "array", "items": {"type": "string"},
                           "description": "Only these data fields per row: keep pages small."},
                "order": {"type": "string", "description": "A field to sort by, - for descending: -followers, next_at."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
                "cursor": {"type": "string", "description": "next_cursor from the previous page."},
                "query": {"type": "boolean", "description": "true: return rows even with no filter (the first page)."},
                "suppressions": {"type": "boolean", "description": "List the suppression list instead of tables."},
                "client": {"type": "string", "description": "With suppressions: one client's list; \"none\" for the "
                                                            "workspace-wide list alone."},
            },
        },
        "annotations": _RO,
    },
    {
        "name": "table_write",
        "title": "Write workspace tables",
        "description": (
            "Change the workspace's tables and suppression list. Free. action: upsert (1-500 rows; "
            "the first write to a new name creates the table; rows merge by identity: email, "
            "LinkedIn URL, phone, or handle with platform; status and next_at are row fields; the "
            "answer says which of them other tables already hold), update (by keys, or by filter "
            "with limit; set holds status, next_at and data fields, null removes a field; "
            "if_status makes it a claim: only rows still in that status change, so two routines "
            "never take the same rows), delete (by keys, or filter with limit), create (optional: "
            "set the key, description or columns up front), edit (title, description, columns, rename), "
            "drop (needs confirm: true, after the user agreed), suppress / unsuppress (subjects: "
            "emails, domains, LinkedIn URLs, phones, platform:handle; a suppressed person is never "
            "sent to again on any channel)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["upsert", "update", "delete", "create", "edit", "drop",
                                                      "suppress", "unsuppress"]},
                "table": {"type": "string"},
                "rows": {"type": "array", "items": {"type": "object"}, "maxItems": 500},
                "mode": {"type": "string", "enum": ["merge", "replace"], "default": "merge"},
                "status": {"description": "upsert: status for rows this call creates (default new). update/delete: filter.",
                           "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "keys": {"type": "array", "items": {"type": "string"},
                         "description": "Rows by key or any identity they carry (email, URL, instagram:handle)."},
                "where": {"type": "object"},
                "due": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                "set": {"type": "object", "description": "update: {\"status\": \"approved\", \"next_at\": \"+4d\", \"notes\": \"...\"}."},
                "if_status": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}]},
                "key": {"type": "string", "description": "create: auto (people), domain (companies), email, linkedin, phone, handle or field:<name>."},
                "title": {"type": "string"},
                "description": {"type": "string", "description": "What the list is for, for the next agent."},
                "columns": {"type": "array"},
                "rename": {"type": "string"},
                "confirm": {"type": "boolean"},
                "subjects": {"type": "array", "items": {"type": "string"}},
                "reason": {"type": "string", "enum": list(tables_mod.REASONS)},
                "note": {"type": "string"},
                "platform": {"type": "string", "description": "For bare @handles in subjects."},
                "client": {"type": "string", "description": "suppress / unsuppress: one client's list (a workspace "
                                                            "that sends for several clients); left out, the "
                                                            "workspace-wide list that binds every send."},
            },
            "required": ["action"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
    },
]
SKILL_TOOLS = [
    {
        "name": "skills",
        "title": "Workspace skills: list them, read one",
        "description": (
            "Skills people in this workspace saved for their agents: a SKILL.md (what to do, step by step) "
            "and the text files beside it, shared with the whole team or kept for one person. Free. No "
            "arguments: the skills you may use, each with its description. name: that skill in full; content "
            "is its SKILL.md, follow it when the task matches its description. name with file: one of the "
            "files its SKILL.md points to. with_files: every file's text at once, to install the skill in a "
            "local skills folder when the user asks."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "A skill's name, e.g. cold-email-voice."},
                "file": {"type": "string", "description": "With name: one file of the skill, e.g. references/examples.md."},
                "with_files": {"type": "boolean", "description": "With name: the text of every file too."},
                "scope": {"type": "string", "enum": list(skills_mod.SCOPES),
                          "description": "Without name: only your own (personal) or only the team's."},
            },
        },
        "annotations": _RO,
    },
    {
        "name": "skill_write",
        "title": "Save, share or delete a workspace skill",
        "description": (
            "Keep a skill in this workspace so agents can use it, share it with the team, or delete it. Free. "
            "Only when the user asked. action save: content is the whole text of SKILL.md (front matter with "
            "name and description first), files the text files beside it as {path: text} (references, "
            "templates, scripts; no binaries), scope personal (only the user, the default) or team (everyone "
            "in the workspace and their agents); saving under the name of a skill the user may change replaces "
            "it with this version. action share: set scope on an existing skill. action delete: needs confirm: "
            "true, after the user agreed. Its author may change a skill, and an admin a team skill."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["save", "share", "delete"]},
                "name": {"type": "string", "description": "share and delete: the skill. save: used when SKILL.md "
                                                          "has no name line."},
                "content": {"type": "string", "description": "save: the text of SKILL.md."},
                "files": {"type": "object", "additionalProperties": {"type": "string"},
                          "description": "save: {\"references/voice.md\": \"...\"}, text files only."},
                "scope": {"type": "string", "enum": list(skills_mod.SCOPES)},
                "confirm": {"type": "boolean"},
            },
            "required": ["action"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
    },
]
CLIENT_SCHEMA = {"type": "string", "description": "Label the run with one of the workspace's clients, so runs and spend "
                                                  "read per client. A send takes its mailbox's or account's client "
                                                  "whatever is passed."}
RUN_TABLE_PROPS = {"record": RECORD_SCHEMA, "into": INTO_SCHEMA, "allow_repeat": ALLOW_REPEAT_SCHEMA,
                   "client": CLIENT_SCHEMA}
BATCH_TABLE_PROPS = {"record": BATCH_RECORD_SCHEMA, "into": INTO_SCHEMA, "allow_repeat": ALLOW_REPEAT_SCHEMA,
                     "client": CLIENT_SCHEMA}


MINTER_TOOLS = [
    {
        "name": "create_trial",
        "title": "Create a prospect trial",
        "description": (
            "Create a trial workspace for a prospect's email: funded with trial credit, "
            "with an expiring live API key, plus one ready-to-send message per surface "
            "(`paste` for any agent with a shell, `claude_ai` and `chatgpt` with a keyed "
            "connector URL). Free to call; the credit is what it gives away, capped per "
            "trial and per day (`limits` in the reply). The key and messages are returned "
            "only once and are a credential: hand them to the user to send privately, "
            "never post or send them yourself. One trial per email; an email that "
            "already has a workspace is refused."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "email": {"type": "string", "description": "The prospect's email; the workspace belongs to it."},
                "organization_name": {"type": "string", "description": "Defaults to the email's domain."},
                "credit": {"type": "string", "default": "5", "description": "USD of trial credit, e.g. '5'."},
                "expires_days": {"type": "integer", "default": 14, "minimum": 1},
                "preset": {"type": "string", "enum": list(trials.PRESETS),
                           "description": "The first task the message asks for; ignored when `task` is set."},
                "task": {"type": "string", "description": "A custom first task, written for this prospect."},
                "context": {"type": "string", "description": "One or two lines about the prospect's business, put in the message as 'About me'."},
            },
            "required": ["email"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "trials",
        "title": "List trials, or revoke one",
        "description": (
            "Without arguments: the trials this workspace minted, with credit, spend, "
            "runs, last use, whether the prospect signed in, and today's remaining "
            "`limits`. With `revoke` set to a trial's organization_id: revoke its trial "
            "key (for a leaked message); the workspace and its history stay."),
        "inputSchema": {
            "type": "object",
            "properties": {"revoke": {"type": "string", "description": "organization_id of the trial whose key to revoke."}},
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": True, "openWorldHint": False},
    },
]


def _tables_on(auth: AuthContext, db) -> bool:
    return features.enabled(db, auth.organization.id, "tables")


LOOP_TOOL_NAMES = ("loop", "loops")


def _tools_for(auth: AuthContext, db) -> list[dict]:
    tools = list(TOOLS)
    if not loops_mod.available(auth):
        tools = [t for t in tools if t["name"] not in LOOP_TOOL_NAMES]
    if _tables_on(auth, db):
        extended = []
        for t in tools:
            extra = {"run": RUN_TABLE_PROPS, "batch_run": BATCH_TABLE_PROPS}.get(t["name"])
            if extra:
                t = {**t, "inputSchema": {**t["inputSchema"], "properties": {**t["inputSchema"]["properties"], **extra}}}
            extended.append(t)
        tools = extended[:-1] + TABLE_TOOLS + extended[-1:]
    tools = tools[:-1] + SKILL_TOOLS + tools[-1:]
    return tools + MINTER_TOOLS if trials.is_minter(auth) else tools


def _people_search_prices(markup_bps: int) -> dict[str, str]:
    """Priced by the catalog."""
    from .adapters import apollo, icypeas
    lead, revealed = icypeas.PRICING["people.search"], apollo.PRICING["people.search"]

    def usd(list_micro: int) -> str:
        return "$" + billing.from_micro(pricing.at_workspace_markup(list_micro, markup_bps))
    return {"{lead_call}": usd(lead["base"]), "{lead_person}": usd(lead["per_result"]),
            "{apollo_person}": usd(revealed["per_result"])}


def _rules_for(auth: AuthContext, db) -> str:
    """The spending and tables rules at this workspace's prices."""
    base = INSTRUCTIONS + " " + TABLES_INSTRUCTIONS if _tables_on(auth, db) else INSTRUCTIONS
    for token, figure in _people_search_prices(pricing.workspace_markup_bps(db, auth.organization.id)).items():
        base = base.replace(token, figure)
    return base


def loop_instructions(auth: AuthContext, db) -> str:
    """What a loop's own agent reads (app/loops.py): the same rules, without the
    first-job offer or the loop tools it is not given."""
    skills = skills_mod.index(db, auth, for_loop=True)
    return _rules_for(auth, db) + ("\n\n" + skills if skills else "") + "\n\n" + agent_feedback.INSTRUCTIONS


def _instructions_for(auth: AuthContext, db) -> str:
    base = _rules_for(auth, db)
    if loops_mod.available(auth):
        base += " " + LOOPS_INSTRUCTIONS
    base += "\n\n" + skills_mod.index(db, auth)
    if whitelabel.applies(auth):
        return whitelabel.scrub_text(base + "\n\n" + agent_feedback.INSTRUCTIONS)
    first = first_run.hint(db, auth.organization.id)
    if first:
        base += ("\n\nNew workspace: nothing has run here yet. When the user has no task in mind, offer this "
                 f"first job ({first['title']}): {first['prompt']}")
    return base + "\n\n" + agent_feedback.INSTRUCTIONS


LOW_BALANCE = 5.0
FIRST_RUN_TOOLS = {"balance", "discover", "tables"}


def _with_first_run(name: str, payload, auth: AuthContext, db):
    if name not in FIRST_RUN_TOOLS or not isinstance(payload, dict) or "first_run" in payload \
            or whitelabel.applies(auth):
        return payload
    first = first_run.hint(db, auth.organization.id)
    return {**payload, "first_run": first} if first else payload


def _unbranded(payload, auth: AuthContext):
    """What a partner's customer reads: the payload without our brand (app/whitelabel.py)."""
    return whitelabel.scrub(payload) if whitelabel.applies(auth) else payload


def _result(payload: dict, *, is_error: bool = False) -> dict:
    body = {"content": [{"type": "text", "text": json.dumps(payload, indent=1)}]}
    if is_error:
        body["isError"] = True
    else:
        body["structuredContent"] = payload
    return body


def _call_tool(name: str, args: dict, auth: AuthContext, db) -> dict:
    if name not in {t["name"] for t in _tools_for(auth, db)}:
        raise ApiError("invalid_request", f"Unknown tool '{name}'.", 400)

    if name == "create_trial":
        payload = trials_api.mint(db, auth, trials_api.MintTrialBody(**args))
    elif name == "trials":
        payload = (trials_api.revoke(db, auth, args["revoke"]) if args.get("revoke")
                   else trials_api.listing(db, auth))
    elif name == "discover":
        payload = v1.discover(v1.DiscoverRequest(**args), db=db)
    elif name == "inspect":
        payload = v1.inspect(v1.InspectRequest(**args), auth=auth, db=db)
    elif name == "run":
        body = v1.RunRequest(
            capability=args.get("capability"), input=args.get("input") or {},
            provider=args.get("provider") if args.get("endpoint") else None,
            endpoint=args.get("endpoint"), path=args.get("path"), query=args.get("query"),
            routing=v1.RoutingOptions(
                provider=args.get("provider", "auto"),
                strategy=args.get("strategy", "best_value"),
                max_cost=args.get("max_cost"),
                allow_fallback=args.get("allow_fallback", True),
                prefer=args.get("prefer"),
                fresh=bool(args.get("fresh", False)),
                allow_repeat=bool(args.get("allow_repeat", False)),
                client=args.get("client")),
            response=v1.ResponseOptions(include_raw=bool(args.get("include_raw", False))),
            record=args.get("record"), into=args.get("into"),
            wait_seconds=int(args.get("wait_seconds", 25)))
        payload = v1.run_capability(body, Response(), auth=auth,
                                    idempotency_key=args.get("idempotency_key"), db=db)
    elif name == "batch_run":
        payload = _batch_run(args, auth, db)
    elif name == "runs":
        payload = v1.list_runs(auth=auth, db=db, status=args.get("status"),
                               capability=args.get("capability"),
                               provider=args.get("provider"), endpoint=args.get("endpoint"),
                               api_key_id=None, client=args.get("client"),
                               limit=int(args.get("limit", 50)), user_id=args.get("user_id"))
    elif name == "get_run":
        payload = v1.get_run(args["run_id"], Response(), wait=int(args.get("wait", 0)), auth=auth, db=db)
    elif name == "watch":
        if args.get("watch_id"):
            payload = v1.refresh_watch(args["watch_id"], Response(), wait=int(args.get("wait_seconds", 25)),
                                       auth=auth, db=db)
        else:
            body = v1.WatchRequest(
                name=args.get("name"), capability=args.get("capability"), input=args.get("input") or {},
                provider=args.get("provider") if args.get("endpoint") else None,
                endpoint=args.get("endpoint"), path=args.get("path"), query=args.get("query"),
                routing=v1.RoutingOptions(
                    provider=args.get("provider", "auto"),
                    strategy=args.get("strategy", "best_value"),
                    max_cost=args.get("max_cost"),
                    allow_fallback=args.get("allow_fallback", True),
                    prefer=args.get("prefer")),
                wait_seconds=int(args.get("wait_seconds", 25)))
            payload = v1.create_watch(body, Response(), auth=auth, db=db)
    elif name == "watches":
        if args.get("watch_id"):
            payload = v1.get_watch(args["watch_id"], Response(), wait=int(args.get("wait", 0)), auth=auth, db=db)
        else:
            payload = v1.list_watches(auth=auth, db=db, limit=int(args.get("limit", 50)))
    elif name == "loop":
        payload = loops_mod.tool_write(db, auth, args)
    elif name == "loops":
        payload = loops_mod.tool_read(db, auth, args)
    elif name == "events":
        payload = events_mod.listing(db, auth.organization.id, after=args.get("after"), since=args.get("since"),
                                     types=args.get("types"), limit=int(args.get("limit", 50)))
    elif name == "history":
        if args.get("subjects") is not None:
            payload = v1.batch_history(v1.HistoryRequest(subjects=args["subjects"], kind=args.get("kind")),
                                       auth=auth, db=db)
        else:
            payload = v1.get_history(q=args.get("subject") or "", kind=args.get("kind"),
                                     limit=int(args.get("limit", 50)), auth=auth, db=db)
    elif name == "tables":
        payload = _tables_read(args, auth, db)
    elif name == "table_write":
        payload = _table_write(args, auth, db)
    elif name == "skills":
        payload = (skills_mod.read(db, auth, args["name"], file=args.get("file"),
                                   with_files=args.get("with_files") is True)
                   if args.get("name") else skills_mod.listing(db, auth, scope=args.get("scope")))
    elif name == "skill_write":
        payload = _skill_write(args, auth, db)
    elif name == "feedback":
        payload = agent_feedback.submit_from_mcp(args, auth.organization.id)
    else:
        payload = v1.get_wallet(auth=auth, db=db)
        if float(payload["available"]) < LOW_BALANCE:
            payload = {**payload, **pay_links.offer(db, auth.organization.id, 0)}
    return _result(_unbranded(_with_first_run(name, payload, auth, db), auth))


def _tables_read(args: dict, auth: AuthContext, db) -> dict:
    org = auth.organization.id
    if args.get("suppressions"):
        return tables_mod.list_suppressions(db, org, limit=args.get("limit"), cursor=args.get("cursor"),
                                            client=args.get("client"))
    if not args.get("table"):
        return tables_mod.list_tables(db, org)
    filters = ("status", "where", "due", "fields", "order", "cursor", "query")
    if not any(args.get(k) not in (None, "", [], {}) for k in filters):
        return tables_mod.describe(db, org, args["table"])
    return tables_mod.query_rows(db, org, args["table"], status=args.get("status"), where=args.get("where"),
                                 due=args.get("due"), fields=args.get("fields"), order=args.get("order"),
                                 limit=args.get("limit"), cursor=args.get("cursor"))


def _table_write(args: dict, auth: AuthContext, db) -> dict:
    org, action = auth.organization.id, args.get("action")
    if action in ("suppress", "unsuppress"):
        if action == "suppress":
            return tables_mod.suppress(db, org, args.get("subjects"), reason=args.get("reason") or "manual",
                                       note=args.get("note"), platform=args.get("platform"),
                                       client=args.get("client"))
        return tables_mod.unsuppress(db, org, args.get("subjects"), platform=args.get("platform"),
                                     client=args.get("client"))
    if not args.get("table"):
        raise ApiError("invalid_request", f"{action} needs table.", 400)
    table = args["table"]
    if action == "upsert":
        return tables_mod.upsert(db, org, table, args.get("rows"), mode=args.get("mode") or "merge",
                                 default_status=args.get("status") if isinstance(args.get("status"), str) else None,
                                 create={"title": args.get("title"), "description": args.get("description"),
                                         "key": args.get("key"), "columns": args.get("columns")})
    if action == "update":
        return tables_mod.update_rows(db, org, table, keys=args.get("keys"), status=args.get("status"),
                                      where=args.get("where"), due=args.get("due"), set_=args.get("set"),
                                      if_status=args.get("if_status"), limit=args.get("limit"))
    if action == "delete":
        return tables_mod.delete_rows(db, org, table, keys=args.get("keys"), status=args.get("status"),
                                      where=args.get("where"), due=args.get("due"), limit=args.get("limit"))
    if action == "create":
        t = tables_mod.create_table(db, org, table, title=args.get("title"), description=args.get("description"),
                                    key=args.get("key"), columns=args.get("columns"))
        return tables_mod.table_summary(t)
    if action == "edit":
        edits = {k: args[k] for k in ("title", "description", "columns") if k in args}
        t = tables_mod.update_table(db, org, table, rename=args.get("rename"), **edits)
        return tables_mod.table_summary(t)
    if action == "drop":
        return tables_mod.drop_table(db, org, table, confirm=args.get("confirm") is True)
    raise ApiError("invalid_request", "action is one of upsert, update, delete, create, edit, drop, suppress, "
                                      "unsuppress.", 400)


def _skill_write(args: dict, auth: AuthContext, db) -> dict:
    action = args.get("action")
    if action == "save":
        return skills_mod.save(db, auth, args.get("content") or "", files=args.get("files"),
                               scope=args.get("scope"), name=args.get("name"))
    if action not in ("share", "delete"):
        raise ApiError("invalid_request", "action is one of save, share, delete.", 400)
    if not args.get("name"):
        raise ApiError("invalid_request", f"{action} needs name.", 400)
    if action == "share":
        return skills_mod.set_scope(db, auth, args["name"], args.get("scope"))
    if args.get("confirm") is not True:
        raise ApiError("invalid_request", "delete needs confirm: true, once the user agreed to delete it.", 400)
    return skills_mod.delete(db, auth, args["name"])


def _batch_run(args: dict, auth: AuthContext, db) -> dict:
    inputs = args.get("inputs")
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 200 or not all(isinstance(i, dict) for i in inputs):
        raise err("invalid_request", "inputs must contain 1 to 200 objects.")
    per_item = billing.to_micro(args["max_cost"]) if args.get("max_cost") is not None else None
    total_cap = billing.to_micro(args["max_total_cost"])
    if (per_item is not None and per_item <= 0) or total_cap <= 0:
        raise err("invalid_request", "max_cost and max_total_cost must be positive.")
    caps = _item_caps(args["capability"], inputs, per_item, auth, db)
    required_cap = sum(caps)
    if required_cap > total_cap:
        raise err("cost_limit_exceeded",
                  f"The batch can reserve up to ${billing.from_micro(required_cap)}, above max_total_cost "
                  f"${billing.from_micro(total_cap)}. Lower the item count or raise the total cap.",
                  {"required_total": billing.from_micro(required_cap), "max_total_cost": billing.from_micro(total_cap)})

    base_key = str(args["idempotency_key"]).strip()
    if not base_key:
        raise err("invalid_request", "idempotency_key must not be empty.")
    links = _batch_links(args.get("record"), len(inputs), auth, db)
    run_ids, replayed = [], set()
    for index, item in enumerate(inputs):
        body = v1.RunRequest(
            capability=args["capability"], input=item,
            routing=v1.RoutingOptions(provider=args.get("provider", "auto"),
                                      strategy=args.get("strategy", "best_value"),
                                      max_cost=billing.from_micro(caps[index]),
                                      allow_fallback=args.get("allow_fallback", True),
                                      prefer=args.get("prefer"),
                                      fresh=bool(args.get("fresh", False)),
                                      allow_repeat=bool(args.get("allow_repeat", False)),
                client=args.get("client")),
            record=links[index] if links else None, into=args.get("into"),
            wait_seconds=0)
        response = Response()
        try:
            submitted = v1.run_capability(body, response, auth=auth,
                                          idempotency_key=f"{base_key}:{index}", db=db)
        except ApiError as e:
            if e.code not in sendguard.BLOCKING or not (e.details or {}).get("run_id"):
                raise
            run_ids.append(e.details["run_id"])
            continue
        run_ids.append(submitted["run_id"])
        if response.headers.get("Idempotent-Replay"):
            replayed.add(submitted["run_id"])

    deadline = time.monotonic() + max(0, min(int(args.get("wait_seconds", 45)), 120))
    for run_id in run_ids:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        worker.wait(run_id, remaining, lambda rid=run_id: _run_done(db, rid))

    db.expire_all()
    rows = [db.get(ApiRun, run_id) for run_id in run_ids]
    items = [v1.run_payload(row) for row in rows if row is not None]
    steps = merge_steps([item.pop("next_steps", []) for item in items])
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
        if item["run_id"] in replayed:
            item["replayed"] = True
    charged = sum(row.charged_micro or 0 for row in rows if row is not None and row.id not in replayed)
    receipt = {"currency": "USD", "charged": billing.from_micro(charged),
               "max_total_cost": billing.from_micro(total_cap)}
    if replayed:
        earlier = sum(row.charged_micro or 0 for row in rows if row is not None and row.id in replayed)
        receipt["replayed"] = {"count": len(replayed), "charged": billing.from_micro(earlier),
                               "note": "Items an earlier call already ran under the same keys: returned, "
                                       "not run or billed again; their charge is not in charged."}
    return {"done": len(items) == len(run_ids) and all(item["done"] for item in items),
            "count": len(run_ids), "counts": counts, "billing": receipt,
            "run_ids": run_ids, "items": items, **({"next_steps": steps} if steps else {})}


def _item_caps(capability: str, inputs: list[dict], per_item: int | None, auth: AuthContext, db) -> list[int]:
    """Each item's max_cost: the caller's, raised to the full waterfall on a
    lookup (executor.full_waterfall_opts does the same per run), or the full
    waterfall's price for that input when the caller set none."""
    from . import executor, pricing
    from .routing import full_waterfall, waterfall_cost_micro
    org_id = auth.organization.id
    bps = pricing.workspace_markup_bps(db, org_id)
    caps = []
    for item in inputs:
        full = None
        if per_item is None or full_waterfall(capability):
            full = waterfall_cost_micro(capability, executor.input_quoter(db, org_id, capability, item))
            full = pricing.at_workspace_markup(full, bps) if full is not None else None
        known = [c for c in (per_item, full) if c is not None]
        if not known:
            raise err("invalid_request", f"No provider can price '{capability}' for this input; pass max_cost.")
        caps.append(max(known))
    return caps


def _batch_links(record, n: int, auth: AuthContext, db) -> list[dict] | None:
    """One record link per input, every row checked before anything is submitted."""
    if record is None:
        return None
    features.require(db, auth.organization.id, "tables")
    if not isinstance(record, dict) or not isinstance(record.get("table"), str) \
            or not isinstance(record.get("keys"), list) or len(record["keys"]) != n:
        raise err("invalid_request", "record on batch_run is {table, keys: [one row key per input, same order], "
                                     "set, save, on_miss}.")
    t = tables_mod.get_table(db, auth.organization.id, record["table"])
    missing = [k for k in record["keys"] if tables_mod.find_row(db, t, k) is None]
    if missing:
        raise err("invalid_request", f"{len(missing)} key(s) name no row in '{t.name}', so nothing was run: "
                                     f"{', '.join(map(str, missing[:5]))}.")
    shared = {k: record[k] for k in ("set", "save", "on_miss") if record.get(k) is not None}
    return [{"table": record["table"], "key": k, **shared} for k in record["keys"]]


def _run_done(db, run_id: str) -> bool:
    db.expire_all()
    row = db.get(ApiRun, run_id)
    return row is not None and row.status in v1.TERMINAL


def _rpc_error(id_, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}


def _method_not_found(id_, method: str) -> dict:
    """-32601 that says what to send instead. The code is the signal a
    2026-07-28 client acts on when its server/discover probe lands here (it
    falls back to initialize), so the code and the HTTP 200 stay as they were;
    the message and `data` are for whoever reads the error."""
    if method == "server/discover":
        hint = (f"This server uses the initialize handshake (protocol {PROTOCOL_VERSIONS[0]} and earlier): "
                "send initialize, then tools/list.")
    else:
        hint = "This server offers tools only: tools/list names them, tools/call runs one."
    reply = _rpc_error(id_, -32601, f"Method not found: {method}. {hint}")
    reply["error"]["data"] = {"hint": hint, "methods": list(METHODS), "protocolVersions": list(PROTOCOL_VERSIONS)}
    return reply


def _server_info(auth: AuthContext, directory: str | None) -> dict:
    return (whitelabel.SERVER_INFO if whitelabel.applies(auth) and not directory else
            {"name": "routergrowth", "title": "RouterGrowth", "version": "0.1.0"})


def _instructions(auth: AuthContext, db, directory: str | None) -> str:
    from . import mcp_directory
    return mcp_directory.instructions(directory) if directory else _instructions_for(auth, db)


def _modern_on(auth: AuthContext) -> bool:
    """Whether this workspace is served protocol 2026-07-28 (settings.mcp_modern_workspaces)."""
    raw = get_settings().mcp_modern_workspaces.strip()
    return raw == "all" or auth.organization.id in {o.strip() for o in raw.split(",") if o.strip()}


def _is_modern(msg: dict, headers: dict) -> bool:
    """Whether a message opens the modern way. initialize always selects the
    handshake. Otherwise a version header that is not a handshake revision, a
    per-request version in params._meta, or server/discover itself select the
    modern path, where a request that does not hold together is told why."""
    if msg.get("method") == "initialize":
        return False
    version = headers.get("mcp-protocol-version")
    if version is not None and version not in PROTOCOL_VERSIONS:
        return True
    params = msg.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return (isinstance(meta, dict) and META_VERSION in meta) or msg.get("method") == "server/discover"


def _header_value(value: str | None) -> str | None:
    """A mirrored header as the client meant it: verbatim, or decoded when it
    carries the =?base64?...?= wrapper used for names that are not plain ASCII.
    A wrapper that does not decode is None, so it never matches a body value."""
    match = _BASE64_HEADER.fullmatch(value) if value is not None else None
    if match is None:
        return value
    try:
        return base64.b64decode(match.group(1), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def _unsupported_version(requested) -> tuple[int, str, dict]:
    return -32022, "Unsupported protocol version", {"supported": [*MODERN_VERSIONS, *PROTOCOL_VERSIONS],
                                                     "requested": requested}


def _modern_rejection(msg: dict, headers: dict) -> tuple[int, str, dict | None] | None:
    """The first check a modern request fails, as (code, message, data), or None
    when it holds together: the envelope in params._meta, then the headers
    against the body (a client that disagrees with itself is told so before it
    is told its version is unsupported), then the version."""
    for name in headers.get("repeated", ()):
        return -32020, f"{name} header appears more than once", None
    params = msg.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if not isinstance(meta, dict):
        return -32602, f"params._meta must be an object carrying '{META_VERSION}' and '{META_CAPABILITIES}'", None
    missing = [key for key in (META_VERSION, META_CAPABILITIES) if key not in meta]
    if missing:
        return -32602, f"params._meta is missing the required key(s): {', '.join(missing)}", None
    version = meta[META_VERSION]
    sent = headers.get("mcp-protocol-version")
    if sent is None or sent != version:
        return -32020, "MCP-Protocol-Version header does not match the protocol version in params._meta", None
    if headers.get("mcp-method") != msg.get("method"):
        return -32020, "Mcp-Method header does not match the request body's method", None
    name = params.get("name") if msg.get("method") == "tools/call" else None
    if name is not None and _header_value(headers.get("mcp-name")) != name:
        return -32020, "Mcp-Name header does not match the request body's 'name' parameter", None
    if version not in MODERN_VERSIONS:
        return _unsupported_version(version)
    return None


def _handle_modern(msg: dict, headers: dict, auth: AuthContext, db, *,
                   directory: str | None = None) -> tuple[int, dict | None]:
    """One 2026-07-28 message in, (HTTP status, JSON-RPC reply) out. Tools run
    through _handle, the same code as the handshake revisions; this adds what
    the revision asks for around them: the per-request checks, resultType on
    every result, the cache hints on lists, and HTTP statuses on errors."""
    def refuse(id_, code: int, message: str, data: dict | None = None) -> tuple[int, dict]:
        reply = _rpc_error(id_, code, message)
        if data is not None:
            reply["error"]["data"] = data
        return MODERN_STATUS.get(code, 200), reply

    if "id" not in msg:
        requested = headers.get("mcp-protocol-version", "")
        return (202, None) if requested in MODERN_VERSIONS else refuse(None, *_unsupported_version(requested))
    id_, method = msg.get("id"), msg.get("method")
    if not isinstance(method, str):
        return refuse(id_, -32600, "Invalid request: missing method.")
    rejected = _modern_rejection(msg, headers)
    if rejected:
        return refuse(id_, *rejected)

    if method == "server/discover":
        try:
            info = msg["params"]["_meta"].get(META_CLIENT)
            first_run.record_tool_call(db, auth.organization.id, method,
                                       client=str(info.get("name") or "") if isinstance(info, dict) else None)
        except Exception:
            db.rollback()
            log.exception("mcp call count failed method=%s", method)
        result = {"supportedVersions": list(MODERN_VERSIONS), "capabilities": CAPABILITIES,
                  "instructions": _instructions(auth, db, directory)}
    elif method in ("tools/list", "tools/call", "ping") or method in EMPTY_LISTS:
        reply = _handle(msg, auth, db, directory=directory)
        if "result" not in reply:
            return MODERN_STATUS.get(reply["error"]["code"], 200), reply
        result = dict(reply["result"])
    else:
        hint = "This server offers tools only: tools/list names them, tools/call runs one."
        return refuse(id_, -32601, f"Method not found: {method}. {hint}",
                      {"hint": hint, "methods": list(MODERN_METHODS)})

    result["resultType"] = "complete"
    if method not in ("tools/call", "ping"):
        result.update(ttlMs=0, cacheScope="private")
    result["_meta"] = {**(result.get("_meta") or {}), META_SERVER: _server_info(auth, directory)}
    return 200, {"jsonrpc": "2.0", "id": id_, "result": result}


def _handle(msg: dict, auth: AuthContext, db, *, directory: str | None = None) -> dict | None:
    """One JSON-RPC message in, one response out (None for notifications)."""
    from . import mcp_directory

    id_ = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if not isinstance(method, str):
        return _rpc_error(id_, -32600, "Invalid request: missing method.")
    if method.startswith("notifications/"):
        return None
    if method in ("initialize", "tools/list", "tools/call"):
        try:
            info = params.get("clientInfo") if method == "initialize" else None
            first_run.record_tool_call(db, auth.organization.id,
                                       str(params.get("name")) if method == "tools/call" else method,
                                       client=str(info.get("name") or "") if isinstance(info, dict) else None)
        except Exception:
            db.rollback()
            log.exception("mcp call count failed method=%s", method)

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {"jsonrpc": "2.0", "id": id_, "result": {
            "protocolVersion": version,
            "capabilities": CAPABILITIES,
            "serverInfo": _server_info(auth, directory),
            "instructions": _instructions(auth, db, directory),
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": id_, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": id_, "result": {"tools": mcp_directory.definitions(auth, db, directory)[0] if directory else _unbranded(_tools_for(auth, db), auth)}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            result = mcp_directory.call(name, args, auth, db, directory) if directory else _call_tool(name, args, auth, db)
        except ApiError as e:
            result = _result(_unbranded(e.to_payload(), auth), is_error=True)
        except ValidationError as e:
            result = _result({"error": {"code": "invalid_request",
                                        "message": f"Invalid arguments: {e.errors()[0].get('msg', 'validation failed')}",
                                        "details": {"errors": [
                                            {"field": ".".join(str(p) for p in err_.get("loc", [])),
                                             "message": err_.get("msg")} for err_ in e.errors()]}}},
                             is_error=True)
        except KeyError as e:
            result = _result({"error": {"code": "invalid_request",
                                        "message": f"Missing required argument: {e}."}}, is_error=True)
        except Exception:
            log.exception("mcp tool crashed tool=%s", name)
            result = _result({"error": {"code": "internal_error",
                                        "message": "The tool failed unexpectedly. Nothing was charged without settlement."}},
                             is_error=True)
        return {"jsonrpc": "2.0", "id": id_, "result": result}
    if method in EMPTY_LISTS:
        return {"jsonrpc": "2.0", "id": id_, "result": {EMPTY_LISTS[method]: []}}

    return _method_not_found(id_, method)


@router.post("/mcp")
async def mcp_endpoint(request: Request):
    return await _serve(request, request.headers.get("authorization"), challenge=True)


@router.post("/mcp/directory")
async def mcp_directory_endpoint(request: Request):
    return await _serve_directory(request, "openai", "/mcp/directory")


@router.post("/mcp/claude")
async def mcp_claude_endpoint(request: Request):
    return await _serve_directory(request, "claude", "/mcp/claude")


async def _serve_directory(request: Request, profile: str, path: str) -> Response:
    response = await _serve(request, request.headers.get("authorization"), challenge=True, directory=profile)
    if "www-authenticate" in response.headers:
        issuer = get_settings().public_api_url.rstrip("/")
        response.headers["www-authenticate"] = response.headers["www-authenticate"].replace(
            issuer + "/.well-known/oauth-protected-resource",
            issuer + "/.well-known/oauth-protected-resource" + path)
    return response


@router.post("/mcp/k/{api_key}")
async def mcp_keyed_endpoint(request: Request, api_key: str):
    if not api_key.startswith("rg_") or api_key.startswith(("rg_sess_", "rg_oauth_")):
        return Response(status_code=401, media_type="application/json",
                        content=json.dumps(_rpc_error(None, -32001, "This connector URL needs a RouterGrowth API key after /mcp/k/.")))
    return await _serve(request, f"Bearer {api_key}", challenge=False)


async def _serve(request: Request, authorization: str | None, *, challenge: bool, directory: str | None = None) -> Response:
    try:
        msg = json.loads(await request.body())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return Response(content=json.dumps(_rpc_error(None, -32700, "Parse error: body is not valid JSON.")),
                        media_type="application/json", status_code=400)
    if isinstance(msg, list):
        return Response(content=json.dumps(_rpc_error(None, -32600, "Batching is not supported; send one message per request.")),
                        media_type="application/json", status_code=400)
    if not isinstance(msg, dict):
        return Response(content=json.dumps(_rpc_error(None, -32600, "Invalid request.")),
                        media_type="application/json", status_code=400)

    if not authorization:
        return _challenge(msg.get("id"), NEEDS_KEY)
    names = [name for name, _ in request.headers.items()]
    headers = {name: request.headers[name] for name in ROUTING_HEADERS if name in request.headers}
    headers["repeated"] = [name for name in ROUTING_HEADERS if names.count(name) > 1]
    return await run_in_threadpool(_serve_sync, msg, authorization, challenge, directory, headers)


def _serve_sync(msg: dict, authorization: str, challenge: bool, directory: str | None = None,
                headers: dict | None = None) -> Response:
    db = SessionLocal()
    try:
        try:
            auth = get_auth(authorization=authorization, db=db)
        except ApiError as e:
            if e.status_code == 401 and _partner_key(db, authorization):
                return Response(status_code=401, media_type="application/json",
                                content=json.dumps(_rpc_error(msg.get("id"), -32001, whitelabel.scrub_text(e.message))))
            if e.status_code == 401 and challenge:
                return _challenge(msg.get("id"), e.message, invalid_token=True)
            if e.status_code == 401:
                return Response(status_code=401, media_type="application/json",
                                content=json.dumps(_rpc_error(msg.get("id"), -32001, e.message)))
            raise
        auth.surface = "mcp"
        status = 200
        if _modern_on(auth) and _is_modern(msg, headers or {}):
            status, reply = _handle_modern(msg, headers or {}, auth, db, directory=directory)
        else:
            reply = _handle(msg, auth, db, directory=directory)
    finally:
        db.close()
    if reply is None:
        return Response(status_code=202)
    return Response(content=json.dumps(reply), media_type="application/json", status_code=status)


def _partner_key(db, authorization: str) -> bool:
    """A refused rg_ key (revoked, expired) that a partner minted or that
    belongs to a workspace a partner created."""
    raw = authorization.removeprefix("Bearer ").strip()
    if not raw.startswith(("rg_live_", "rg_test_")):
        return False
    return whitelabel.key_applies(db, db.query(ApiKey).filter(ApiKey.key_hash == hash_api_key(raw)).first())


def _challenge(id_, message: str, *, invalid_token: bool = False) -> Response:
    return Response(status_code=401,
                    headers={"WWW-Authenticate": _www_authenticate(invalid_token=invalid_token)},
                    content=json.dumps(_rpc_error(id_, -32001, message)),
                    media_type="application/json")


@router.get("/mcp/directory")
@router.delete("/mcp/directory")
@router.get("/mcp/claude")
@router.delete("/mcp/claude")
@router.get("/mcp")
@router.delete("/mcp")
@router.get("/mcp/k/{api_key}")
@router.delete("/mcp/k/{api_key}")
async def mcp_method_not_allowed(api_key: str | None = None):
    return Response(status_code=405, headers={"Allow": "POST"},
                    content=json.dumps(_rpc_error(None, -32000, "Use POST with a JSON-RPC message; this server is stateless HTTP.")),
                    media_type="application/json")
