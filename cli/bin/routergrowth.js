#!/usr/bin/env node
/* RouterGrowth CLI: agent-first, zero dependencies, no ANSI colors.
   Config lives in ~/.routergrowth/config.json; env overrides:
   ROUTERGROWTH_API_KEY, ROUTERGROWTH_API_URL. */
import { readFileSync, writeFileSync, mkdirSync, existsSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { randomBytes } from "node:crypto";

const VERSION = "0.7.3";
const CONFIG_DIR = join(homedir(), ".routergrowth");
const CONFIG_PATH = join(CONFIG_DIR, "config.json");
const DEFAULT_API = "https://api.routergrowth.com";
// Accounts on the hosted API start on the dashboard; `signup` only reaches a local development server.
const KEY_STEPS = "Sign up at https://www.routergrowth.com/dashboard (Google, GitHub or an email and password), mint a key under Settings > API keys, then:\n  routergrowth keys add -k <key> -l main";
function hostedApi(url) {
  try { const host = new URL(url).hostname; return /(^|\.)routergrowth\.com$/.test(host) || host === "routergrowth-api.fly.dev"; }
  catch { return false; }
}

// ---------- config ----------
function loadConfig() {
  try { return JSON.parse(readFileSync(CONFIG_PATH, "utf8")); }
  catch { return { api_url: DEFAULT_API, keys: [], active: null }; }
}
function saveConfig(cfg) {
  mkdirSync(CONFIG_DIR, { recursive: true });
  writeFileSync(CONFIG_PATH, JSON.stringify(cfg, null, 2) + "\n", { mode: 0o600 });
}
function apiUrl(cfg) { return process.env.ROUTERGROWTH_API_URL || cfg.api_url || DEFAULT_API; }
function activeKey(cfg) {
  if (process.env.ROUTERGROWTH_API_KEY) return process.env.ROUTERGROWTH_API_KEY;
  const k = cfg.keys.find((k) => k.label === cfg.active);
  return k ? k.key : null;
}

// ---------- args ----------
const argv = process.argv.slice(2);
function flag(names, fallback = undefined) {
  for (let i = 0; i < argv.length; i++) {
    if (names.includes(argv[i])) {
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith("-")) return next;
      return true;
    }
  }
  return fallback;
}
function hasFlag(names) { return argv.some((a) => names.includes(a)); }
function wantsJson() { return hasFlag(["-j", "--json"]); }
function waitSeconds() {
  if (hasFlag(["--no-wait"]) || !hasFlag(["-w", "--wait"])) return 0;
  const value = flag(["-w", "--wait"]);
  if (value === true) return 120;
  const seconds = Number.parseInt(value, 10);
  if (!Number.isFinite(seconds) || seconds < 0) die("--wait must be a number of seconds between 0 and 120.");
  return Math.min(seconds, 120);
}

// ---------- http ----------
async function api(cfg, method, path, body, { auth = true, raw = null, idempotencyKey = null, soft = false } = {}) {
  const headers = { "content-type": raw ? raw.type : "application/json", "user-agent": `routergrowth-cli/${VERSION}` };
  if (auth) {
    const key = activeKey(cfg);
    if (!key) die(`No API key configured. ${KEY_STEPS}`);
    headers.authorization = `Bearer ${key}`;
  }
  if (method === "POST" && path === "/v1/run") headers["idempotency-key"] = idempotencyKey || `cli-${randomBytes(8).toString("hex")}`;
  let res;
  try {
    res = await fetch(apiUrl(cfg) + path, { method, headers, body: raw ? raw.body : (body ? JSON.stringify(body) : undefined) });
  } catch (e) {
    die(`Could not reach ${apiUrl(cfg)} (${e.cause?.code || e.message}).\nCheck your connection and retry. API status: https://www.routergrowth.com/status\nFor a local server, set it with: routergrowth setup --api-url http://localhost:8899`);
  }
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { raw: text }; }
  if (!res.ok) {
    const e = data.error || {};
    // soft: the caller decides (a batch keeps the runs it already submitted)
    if (soft) return { api_error: { ...e, message: e.message || text.slice(0, 300) }, http_status: res.status };
    die(`API error ${res.status}: ${e.code || "unknown"}: ${e.message || text.slice(0, 300)}`);
  }
  return data;
}
function die(msg) { console.error(msg); process.exit(1); }
function out(obj) { console.log(JSON.stringify(obj, null, 2)); }
function jsonFlag(name) {
  const v = flag([name]);
  if (!v || v === true) return undefined;
  try { return JSON.parse(v); } catch { die(`${name} is not valid JSON.`); }
}
// single-quoted for a POSIX shell, so a pasted command survives names like O'Brien
function shq(s) { return `'${String(s).replace(/'/g, `'\\''`)}'`; }
const micro = (v) => Math.round(Number(v || 0) * 1e6);
const fromMicro = (m) => String(+(m / 1e6).toFixed(6));
// fn over items, n at a time; results keep the input order
async function pool(items, n, fn) {
  const results = new Array(items.length);
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(n, items.length) }, async () => {
    while (next < items.length) { const i = next++; results[i] = await fn(items[i], i); }
  }));
  return results;
}

// ---------- run requests ----------
// --provider pins one provider and stops there; --prefer tries one first and keeps the waterfall behind it
function routingFlags() {
  const routing = { provider: flag(["--provider", "-p"], "auto"), strategy: flag(["--strategy"], "best_value"), allow_fallback: true };
  const maxCost = flag(["--max-cost"]);
  if (maxCost && maxCost !== true) routing.max_cost = maxCost;
  const prefer = flag(["--prefer"]);
  if (prefer && prefer !== true) routing.prefer = prefer;
  if (hasFlag(["--allow-repeat"])) routing.allow_repeat = true;
  if (hasFlag(["--fresh"])) routing.fresh = true;
  return routing;
}
// the body /v1/run and /v1/watch share: a capability, or a raw provider endpoint
function runRequest(usage) {
  const c = flag(["-c", "--capability"]), ep = flag(["-e", "--endpoint"]), prov = flag(["-p", "--provider"]);
  let input = flag(["-i", "--input"]);
  const inputFile = flag(["--input-file", "-f"]);
  if (inputFile && inputFile !== true) input = readFileSync(inputFile, "utf8");
  const raw = ep && ep !== true;
  if (raw ? !prov || prov === true : !c || c === true || !input || input === true) die(usage);
  let parsed = {};
  if (input && input !== true) { try { parsed = JSON.parse(input); } catch { die("Input is not valid JSON."); } }
  const routing = routingFlags();
  return raw ? { provider: prov, endpoint: ep, input: parsed, query: jsonFlag("--query"), path: jsonFlag("--path"), routing }
             : { capability: c, input: parsed, routing };
}
// a step's routing as flags: a "rerun with max_cost X" step pasted without --max-cost would miss the same way
const ROUTING_FLAGS = { max_cost: "--max-cost", prefer: "--prefer", provider: "--provider", strategy: "--strategy" };
function routingArgs(routing) {
  const args = [];
  for (const [k, v] of Object.entries(routing || {})) {
    if (ROUTING_FLAGS[k] && v != null && v !== "") args.push(`${ROUTING_FLAGS[k]} ${/^[\w.:@/-]+$/.test(String(v)) ? v : shq(v)}`);
    else if (k === "fresh" && v === true) args.push("--fresh");
    else if (k === "allow_repeat" && v === true) args.push("--allow-repeat");
  }
  return args.map((a) => ` ${a}`).join("");
}
// next_steps as commands to paste; a long input list stays in the JSON result
function nextCommand(s, i) {
  const flags = routingArgs(s.routing);
  if (s.call === "batch_run") {
    const inputs = JSON.stringify(s.inputs || []);
    return inputs.length <= 2000
      ? `routergrowth batch -c ${s.capability} -i ${shq(inputs)}${flags} --max-total-cost USD`
      : `routergrowth batch -c ${s.capability} --input-file F${flags} --max-total-cost USD (F: the ${s.inputs.length} inputs in next_steps[${i}].inputs)`;
  }
  return `routergrowth ${s.call === "watch" ? "watch" : "run"} -c ${s.capability} -i ${shq(JSON.stringify(s.input || {}))}${flags}`;
}
function printNextSteps(steps) {
  (steps || []).forEach((s, i) => console.error(`next, ${s.goal}: ${nextCommand(s, i)}`));
}
// a batch's next steps: the same follow-up across items becomes one batch (usage_guidance.merge_steps)
function mergeSteps(perItem) {
  const merged = new Map();
  for (const steps of perItem) {
    for (const s of steps || []) {
      if (s.call === "watch") continue;
      const key = JSON.stringify([s.capability, s.inputs ? s.goal : s.capability]);
      if (!merged.has(key)) {
        merged.set(key, { goal: s.goal, call: "batch_run", capability: s.capability, inputs: [],
                          ...(s.routing ? { routing: s.routing } : {}), ...(s.note ? { note: s.note } : {}) });
      }
      merged.get(key).inputs.push(...(s.inputs || [s.input]));
    }
  }
  const identity = (i) => JSON.stringify(Object.keys(i).sort().map((k) => [k, i[k]]));
  for (const m of merged.values()) m.inputs = [...new Map(m.inputs.map((i) => [identity(i), i])).values()].slice(0, 200);
  return [...merged.values()].slice(0, 3);
}
function printWatch(d) {
  if (wantsJson()) return out(d);
  const w = d.watch, ch = d.changes;
  console.log(`${w.watch_id}${w.name ? ` (${w.name})` : ""}: ${w.capability || `${w.provider} ${w.endpoint}`} · ${w.records} record(s)${w.key_field ? ` keyed on ${w.key_field}` : ""} · ${w.runs} run(s)`);
  if (d.run) console.log(`run ${d.run.run_id}: ${d.run.status}${d.run.billing && d.run.billing.charged != null ? ` · charged $${d.run.billing.charged}` : ""}`);
  if (ch) {
    console.log(`changes: new ${ch.counts.new}, changed ${ch.counts.changed}, removed ${ch.counts.removed}, unchanged ${ch.counts.unchanged}`);
    if (ch.error) console.error(`last refresh: ${typeof ch.error === "string" ? ch.error : JSON.stringify(ch.error)}`);
    if (ch.new.length || ch.changed.length || ch.removed.length) out({ new: ch.new, changed: ch.changed, removed: ch.removed });
  } else if (d.run && !d.run.done) {
    console.error(`still running: routergrowth watches get ${w.watch_id} --wait 60`);
  }
}
function table(rows, cols) {
  if (!rows.length) { console.log("(none)"); return; }
  const widths = cols.map((c) => Math.max(c.length, ...rows.map((r) => String(r[c] ?? "").length)));
  const line = (vals) => vals.map((v, i) => String(v ?? "").padEnd(widths[i])).join("  ");
  console.log(line(cols));
  console.log(line(widths.map((w) => "-".repeat(w))));
  for (const r of rows) console.log(line(cols.map((c) => r[c])));
}

// ---------- commands ----------
const cmd = argv[0];
const sub = argv[1];
const cfg = loadConfig();

const HELP = `RouterGrowth CLI v${VERSION}: the OpenRouter for GTM.

Usage: routergrowth <command> [options]

Setup
  setup [--api-url URL] [--client NAME]     Configure the CLI and verify the API is reachable
  signup --email E --org NAME               Local development server only: a test workspace and key. The hosted
                                            API refuses it: sign up on the dashboard and add the key you mint there
  keys add -k KEY -l LABEL                  Store an API key locally under a label
  keys list                                 List stored keys (local) and their status
  keys activate -l LABEL                    Make a stored key the active one
  keys remove -l LABEL                      Delete a stored key (local only)
  keys create                               Keys are minted in the dashboard: prints the link
  whoami                                    Show the organization behind the active key

Catalog
  discover -q "QUERY" [-n|-l LIMIT] [--kind capability|endpoint] [--provider P] [-j|--json]
                                            Search capabilities and raw provider endpoints in plain language (free)
  inspect -c CAPABILITY [-j|--json]         Schema, providers, exact price, health, and the waterfall's
                                            max_cost_for_all: the --max-cost that lets every provider try (free)
  inspect -p PROVIDER -e ENDPOINT [-j|--json]
                                            A raw endpoint: the provider's input spec, cost model, health (free)
  endpoints -p PROVIDER [-q TEXT] [-n LIMIT] Raw endpoints one provider serves (free)

Runs
  run -c CAP -i 'JSON' [--input-file F] [--prefer P | --provider P] [--strategy S]
      [--max-cost X] [--fresh] [-w|--wait [SECONDS]] [-o out.json] [-j|--json]
                                            Submit immediately by default; bare --wait polls for up to 120s.
                                            --prefer tries P first and keeps the waterfall behind it; --provider
                                            pins P and stops there. --fresh reruns an input that missed in the last 12 hours
  run -p PROVIDER -e ENDPOINT -i 'JSON' [--query 'JSON'] [--path 'JSON'] [--max-cost X] [-o F]
                                            Execute a raw provider endpoint: the provider's own input and payload,
                                            settled on the provider's measured cost after the run, never above --max-cost
  batch -c CAP (-i '[{...},...]' | --input-file F) --max-total-cost X [--max-cost X] [--prefer P]
        [--idempotency-key K] [-w|--wait [SECONDS]] [-o F] [-j]
                                            One run per input (1 to 200, a JSON array or JSON lines). --max-cost
                                            defaults to inspect's waterfall ceiling; nothing is submitted when
                                            inputs x max-cost exceeds --max-total-cost. Rerun with the same key to
                                            collect or resume: submitted runs replay, nothing is charged twice
  runs [-n LIMIT] [--status S] [-c CAP] [-p PROVIDER] [-e ENDPOINT] [-j]
                                            Recent runs, newest first
  runs get RUN_ID|-r RUN_ID [--wait 60] [-o F]
                                            One run, optionally long-polling until it finishes
  runs stop RUN_ID|-r RUN_ID                Cancel a queued run (an executing run cannot be stopped)
  history SUBJECT [--kind K] [-n LIMIT] [-j] Everything already done to one subject (email, domain,
                                            LinkedIn URL, URL, @handle, phone or name): runs, touches,
                                            paid results to reuse. Free. Check before enriching or messaging.
  history --file subjects.txt [--kind K] [-j] One line per subject: seen / contacted / reusable, the
                                            dedupe pass before a batch
  events [--types a,b] [--after EVT_ID | --since ISO] [-n LIMIT] [--cursor-file F] [-o F] [-j]
                                            What came in on every inbox and connected account, oldest first:
                                            replies, bounces, LinkedIn messages, dropped sessions. Free.
                                            --cursor-file reads the last event id from F and writes the new
                                            one back, so each run returns only what is new

Watches (a saved query: each refresh is billed like a run and answers with what changed)
  watch -c CAP -i 'JSON' [--name N] [--prefer P] [--max-cost X] [--into 'JSON'] [-w|--wait [SECONDS]] [-j]
  watch -p PROVIDER -e ENDPOINT -i 'JSON' [--query 'JSON'] [--path 'JSON'] [--name N] [--max-cost X]
                                            Save the query and run it once: every record is keyed
  watch refresh WATCH_ID [-w|--wait [SECONDS]] [-j]
                                            Rerun it: new and changed records, plus the keys that disappeared
  watches [-n LIMIT] [-j]                   Every watch with its record count and last change
  watches get WATCH_ID [--wait 60] [-j]     One watch and its last changes in full
  watches delete WATCH_ID                   Stop keeping it (its runs stay on record)

Tables (free: lists every agent on the workspace shares, on for every workspace; docs: /docs/api/tables)
  features                                  Show the workspace features. Tables are always on: sends to
                                            suppressed people and repeat first messages are blocked
  tables                                    Every table with row counts by status, and the quota
  tables NAME                               One table: counts by status, rows due, columns, latest rows
  tables create NAME [--key auto|domain|email|linkedin|phone|handle|field:NAME] [--title T] [--description D] [--columns a,b]
                                            Create a table up front (the first row write also creates one)
  tables edit NAME [--title T] [--description D] [--columns a,b] [--rename NEW]
                                            Retitle, describe, set the columns or rename a table
  rows NAME [--status S[,S]] [--due] [--where 'JSON'] [--fields a,b] [--order -field] [-n LIMIT] [--cursor C] [-j]
                                            Query rows; where = {"field": value} or {"field": {"gte": 10000}}
  rows upsert NAME -i '[{...}]' | -f rows.json [--status new] [--description TEXT] [--mode merge|replace]
                                            Insert or merge rows by identity; the first write creates the table
  rows update NAME (--keys a,b | --status S -n LIMIT) --set 'JSON' [--if-status S]
                                            Patch rows; --if-status makes it a claim (only rows still in S change)
  rows delete NAME --keys a,b               Delete rows by key, email or URL
  rows import NAME leads.csv [--status new] Upsert every row of a CSV (1 MB max)
  rows export NAME [-o out.csv]             The whole table as CSV
  tables drop NAME --confirm                Delete a table and its rows for good (suppressions stay)
  suppress list [--kind K] [--reason R]     The suppression list
  suppress add a@x.com,x.com,instagram:bob [--reason unsubscribe|bounce|complaint|not_interested|manual]
                                            Never send to these again, on any channel
  suppress remove a@x.com                   Only if the person asked to hear from you again
  run ... --record 'JSON' --into 'JSON' [--allow-repeat] [--idempotency-key K]
                                            Link a run to a row ({table,key,set,save,on_miss}) or land a list
                                            result as rows ({table,status}); see /docs/api/tables
  batch ... --record '{"table":T,"keys":[...]}'
                                            Link each input to its row: one key per input, same order
  outbound-guard [--days N]                 The repeat first-touch window (default 30 days, 0 = off)

Spend guard
  guard                                     Show the daily cap, the per-run ceiling and today's spend
  guard --daily 25                          Cap spend at $25 per UTC day (runs beyond it end as blocked)
  guard --per-run 1                         Block any single run whose hold exceeds $1 (off by default)
  guard --per-run off                       Remove the per-run ceiling
  guard --off                               Disable the daily cap (its amount is kept for when you turn it back on)

Wallet
  balance                                   Balance, reserved, available
  transactions [-n LIMIT]                   Ledger entries

Environment: ROUTERGROWTH_API_KEY, ROUTERGROWTH_API_URL override the config.
Docs: https://www.routergrowth.com/docs · Dashboard: https://www.routergrowth.com/dashboard`;

async function main() {
  if (!cmd || cmd === "help" || hasFlag(["-h", "--help"])) return console.log(HELP);
  if (hasFlag(["--version"]) || cmd === "version") return console.log(VERSION);

  if (cmd === "setup") {
    const url = flag(["--api-url"]) || cfg.api_url || DEFAULT_API;
    cfg.api_url = url;
    cfg.client = flag(["--client"]) || cfg.client;
    saveConfig(cfg);
    console.log(`Config written to ${CONFIG_PATH}`);
    console.log(`API URL: ${url}`);
    try {
      const r = await fetch(url + "/v1/catalog/capabilities");
      const d = await r.json();
      console.log(`API reachable: ${d.items.length} capabilities in the catalog.`);
    } catch (e) {
      console.log(`API not reachable from here (${e.cause?.code || e.message}). Check https://www.routergrowth.com/status and retry; for a local server use --api-url http://localhost:8899.`);
    }
    if (!activeKey(cfg)) {
      console.log(hostedApi(url) ? `Next: ${KEY_STEPS}`
        : "Next: routergrowth keys add -k <key> -l main  (or, on a local development server: routergrowth signup --email you@company.com --org Acme)");
    }
    return;
  }

  if (cmd === "signup") {
    if (hostedApi(apiUrl(cfg))) die(`There is no signup from the CLI on the hosted API. ${KEY_STEPS}\n(signup works only against a local development server, e.g. routergrowth setup --api-url http://localhost:8899)`);
    const email = flag(["--email"]), org = flag(["--org"]);
    if (!email || !org) die("Usage: routergrowth signup --email you@company.com --org 'Acme'  (local development server only)");
    const d = await api(cfg, "POST", "/v1/dev/signup", { email, organization_name: org }, { auth: false });
    cfg.keys = cfg.keys.filter((k) => k.label !== "default");
    cfg.keys.push({ label: "default", key: d.api_key });
    cfg.active = cfg.active || "default";
    saveConfig(cfg);
    console.log(`Organization created: ${d.organization_id}`);
    console.log(`API key (shown once, saved locally as 'default'): ${d.api_key}`);
    console.log(`Promotional credit: $${d.promotional_credit.amount}`);
    return;
  }

  if (cmd === "keys") {
    if (sub === "add") {
      const key = flag(["-k", "--key"]), label = flag(["-l", "--label"], "main");
      if (!key || key === true) die("Usage: routergrowth keys add -k <key> -l <label>");
      cfg.keys = cfg.keys.filter((k) => k.label !== label);
      cfg.keys.push({ label, key });
      if (!cfg.active) cfg.active = label;
      saveConfig(cfg);
      console.log(`Key '${label}' added${cfg.active === label ? " and activated" : ""}.`);
      return;
    }
    if (sub === "list") {
      table(cfg.keys.map((k) => ({
        label: k.label, key: k.key.slice(0, 11) + "..." + k.key.slice(-4),
        active: k.label === cfg.active ? "yes" : "",
      })), ["label", "key", "active"]);
      return;
    }
    if (sub === "activate") {
      const label = flag(["-l", "--label"]);
      if (!cfg.keys.some((k) => k.label === label)) die(`No stored key labeled '${label}'.`);
      cfg.active = label; saveConfig(cfg);
      console.log(`Key '${label}' activated.`);
      return;
    }
    if (sub === "remove") {
      const label = flag(["-l", "--label"]);
      cfg.keys = cfg.keys.filter((k) => k.label !== label);
      if (cfg.active === label) cfg.active = cfg.keys[0]?.label || null;
      saveConfig(cfg);
      console.log(`Key '${label}' removed.`);
      return;
    }
    if (sub === "create") {
      // Minting needs a dashboard session: an API key cannot create keys, so a
      // leaked key cannot outlive its own revocation.
      die("Keys are minted in the dashboard: https://www.routergrowth.com/dashboard (Settings > API keys).\nThen: routergrowth keys add -k <key> -l <label>");
    }
    die("Usage: routergrowth keys <add|list|activate|remove|create>");
  }

  if (cmd === "whoami") return out(await api(cfg, "GET", "/v1/auth/whoami"));

  if (cmd === "guard") {
    const daily = flag(["--daily"]);
    const perRun = flag(["--per-run"]);
    if (perRun && perRun !== true) {
      const g0 = await api(cfg, "GET", "/v1/spend-guard");
      return out(await api(cfg, "POST", "/v1/spend-guard", { enabled: g0.enabled, daily_limit: g0.daily_limit, per_run_limit: perRun === "off" ? null : String(perRun) }));
    }
    if (hasFlag(["--off"])) {
      // the API falls back to $25 when daily_limit is left out: send the stored amount so switching off keeps it
      const g0 = await api(cfg, "GET", "/v1/spend-guard");
      return out(await api(cfg, "POST", "/v1/spend-guard", { enabled: false, daily_limit: g0.daily_limit }));
    }
    if (daily && daily !== true) return out(await api(cfg, "POST", "/v1/spend-guard", { enabled: true, daily_limit: String(daily) }));
    const g = await api(cfg, "GET", "/v1/spend-guard");
    console.log(g.enabled ? `daily guard ON: $${g.spent_today} spent of $${g.daily_limit} today (UTC), resets ${g.resets_at}` : `daily guard OFF (spent today $${g.spent_today}). Enable: routergrowth guard --daily 25`);
    console.log(g.per_run_limit ? `per-run ceiling ON: runs holding more than $${g.per_run_limit} are blocked` : `per-run ceiling OFF. Enable: routergrowth guard --per-run 1`);
    return;
  }

  if (cmd === "balance") {
    const d = await api(cfg, "GET", "/v1/wallet");
    console.log(`balance   $${d.balance}\nreserved  $${d.reserved}\navailable $${d.available}`);
    return;
  }

  if (cmd === "transactions") {
    const d = await api(cfg, "GET", `/v1/wallet/transactions?limit=${flag(["-n", "--limit"], 20)}`);
    table(d.items.map((t) => ({ when: t.created_at.slice(0, 19), type: t.type, amount: `$${t.amount}`, after: `$${t.balance_after}`, note: (t.note || "").slice(0, 40) })),
          ["when", "type", "amount", "after", "note"]);
    return;
  }

  const health = (h) => (h && h.status ? `${h.status}${h.latency_ms_p50 ? " " + (h.latency_ms_p50 / 1000).toFixed(1) + "s" : ""}` : "unknown");

  if (cmd === "discover") {
    const q = flag(["-q", "--query"]);
    if (!q || q === true) die('Usage: routergrowth discover -q "find a verified email" [-n 10] [--kind capability|endpoint] [--provider dataforseo]');
    const body = { query: q, limit: parseInt(flag(["-n", "-l", "--limit"], 10)) };
    const kind = flag(["--kind"]); if (kind && kind !== true) body.kind = kind;
    const prov = flag(["--provider", "-p"]); if (prov && prov !== true) body.provider = prov;
    const d = await api(cfg, "POST", "/v1/discover", body, { auth: false });
    if (wantsJson()) return out(d);
    table(d.items.map((i) => (i.kind === "endpoint" ? {
      kind: "endpoint", name: `${i.provider} ${i.endpoint}`, status: i.status, score: i.score,
      from: i.cost && i.cost.estimate != null ? `~$${i.cost.estimate}` : (i.cost && i.cost.per_result ? `$${i.cost.per_result}/result` : "measured"),
      health: health(i.health), description: (i.title || i.description || "").slice(0, 44),
    } : {
      kind: "capability", name: i.capability, status: i.status, score: i.score,
      from: i.starting_price ? `$${i.starting_price.amount}` : "n/a",
      health: health(i.health), description: (i.description || "").slice(0, 44),
    })), ["kind", "name", "status", "score", "from", "health", "description"]);
    if (d.hints && d.hints.length) { console.log("\nHints"); for (const h of d.hints) console.log(`  - ${h}`); }
    return;
  }

  if (cmd === "endpoints") {
    const prov = flag(["-p", "--provider"]);
    if (!prov || prov === true) die("Usage: routergrowth endpoints -p dataforseo [-q serp] [-n 50]");
    const q = flag(["-q", "--query"]);
    const d = await api(cfg, "GET", `/v1/catalog/providers/${prov}/endpoints?limit=${flag(["-n", "--limit"], 50)}${q && q !== true ? `&q=${encodeURIComponent(q)}` : ""}`, undefined, { auth: false });
    if (wantsJson()) return out(d);
    console.log(`${prov}: ${d.total} endpoints (${d.status})`);
    table(d.items.map((i) => ({ method: i.method, endpoint: i.endpoint, cost: i.cost && i.cost.estimate != null ? `~$${i.cost.estimate}` : "measured", health: health(i.health), title: (i.title || "").slice(0, 48) })),
          ["method", "endpoint", "cost", "health", "title"]);
    return;
  }

  if (cmd === "inspect") {
    const ep = flag(["-e", "--endpoint"]);
    if (ep && ep !== true) {
      const prov = flag(["-p", "--provider"]);
      if (!prov || prov === true) die("Usage: routergrowth inspect -p dataforseo -e /v3/serp/google/organic/live/advanced");
      const d = await api(cfg, "POST", "/v1/inspect", { provider: prov, endpoint: ep });
      if (wantsJson()) return out(d);
      console.log(`${d.provider} ${d.method} ${d.endpoint}: ${d.title}`);
      console.log(`${d.description}`);
      console.log(`status: ${d.status} · cost: ${d.cost.model}${d.cost.estimate != null ? ` ~$${d.cost.estimate}` : ""}${d.cost.per_result ? ` $${d.cost.per_result}/result` : ""} · hold: $${d.billing.hold} · health: ${health(d.health)}`);
      if (d.wrapped_by && d.wrapped_by.length) console.log(`wrapped by: ${d.wrapped_by.join(", ")}`);
      const inp = d.input || {};
      const required = new Set((inp.body && inp.body.required) || []);
      const fieldLine = (name, f, req) => {
        const t = Array.isArray(f.type) ? f.type.filter((x) => x !== "null").join("/") : (f.type || "any");
        const desc = (f.description || f.title || "").trim();
        const ex = f.prefill != null ? f.prefill : f.default;
        return `  ${name} (${t}${req ? ", required" : ""})${desc ? `: ${desc}` : ""}${ex != null ? `  e.g. ${JSON.stringify(ex)}` : ""}`;
      };
      for (const [k, v] of Object.entries({ pathParams: inp.pathParams, queryParams: inp.queryParams, body: inp.body && inp.body.properties })) {
        if (!v || !Object.keys(v).length) continue;
        console.log(`${k}:`);
        for (const [name, f] of Object.entries(v)) console.log(fieldLine(name, f || {}, k === "body" && required.has(name)));
      }
      if (required.size) console.log(`required: ${[...required].join(", ")}`);
      if (d.example) console.log(`example: ${JSON.stringify(d.example)}`);
      console.log(`run: ${d.run.cli}`);
      if (d.hints && d.hints.length) { console.log("\nHints"); for (const h of d.hints) console.log(`  - ${h}`); }
      return;
    }
    const c = flag(["-c", "--capability"]) || sub;
    if (!c || c === true) die("Usage: routergrowth inspect -c contact.find");
    const d = await api(cfg, "POST", "/v1/inspect", { capability: c });
    if (wantsJson()) return out(d);
    console.log(`${d.capability}: ${d.description}`);
    console.log(`status: ${d.status} · billing: ${d.billing.unit} · no-match billed: ${d.billing.bill_on_no_match}`);
    const props = (d.input_schema && d.input_schema.properties) || {};
    const required = new Set((d.input_schema && d.input_schema.required) || []);
    if (Object.keys(props).length) {
      console.log("input:");
      for (const [name, f] of Object.entries(props)) {
        const t = Array.isArray(f.type) ? f.type.join("/") : (f.type === "array" && f.items && f.items.type ? `array of ${f.items.type}` : (f.type || "any"));
        const en = f.enum || (f.items && f.items.enum);
        const bits = [t + (required.has(name) ? ", required" : "")];
        if (en) bits.push(`one of ${en.join(" | ")}`);
        if (f.default != null) bits.push(`default ${JSON.stringify(f.default)}`);
        console.log(`  ${name} (${bits.join("; ")})${f.description ? `: ${f.description}` : ""}`);
      }
    } else {
      console.log(`input required: ${[...required].join(", ")}`);
    }
    table(d.offers.map((o) => ({
      provider: o.provider, price: o.pricing && o.pricing.by_platform ? `from $${o.price.amount}` : `$${o.price.amount}`,
      status: o.provider_status, executable: o.executable ? "yes" : "no", health: health(o.health),
    })), ["provider", "price", "status", "executable", "health"]);
    for (const o of d.offers) {
      const pr = o.pricing;
      if (!pr) continue;
      if (pr.by_platform) {
        console.log(`\n${o.provider} pricing by platform (quote = base + per_result x limit):`);
        for (const [pf, v] of Object.entries(pr.by_platform)) console.log(`  ${pf.padEnd(12)} base $${v.base}  per result $${v.per_result}`);
      } else if (pr.per_result && Number(pr.per_result) > 0) {
        console.log(`\n${o.provider} pricing: base $${pr.base} + $${pr.per_result} per result (default limit ${pr.default_limit ?? 1})`);
      }
    }
    // the cap to pass as --max-cost: one at the starting price leaves only the first provider, and its miss ends the run
    const w = d.waterfall;
    if (w && w.max_cost_for_all) {
      const pf = w.max_cost_for_all.by_platform;
      console.log(`\nwaterfall: ${(w.providers || []).join(" > ")}${w.runs_every_provider ? " (every live provider tries)" : ""}`);
      console.log(`max_cost_for_all: $${w.max_cost_for_all.amount}${pf ? ` (${Object.entries(pf).map(([k, v]) => `${k} $${v}`).join(", ")})` : ""}: pass it as --max-cost so every provider can try`);
      if (w.note) console.log(w.note);
    }
    return;
  }

  if (cmd === "run") {
    const waitTotal = waitSeconds();
    const req = runRequest(`Usage: routergrowth run -c contact.find -i '{"first_name":"Alex","last_name":"Rivera","company_domain":"example.com"}' [--prefer P] [-o out.json]\n       routergrowth run -p PROVIDER -e ENDPOINT -i '{...}' [--query '{...}'] [--path '{...}'] --max-cost 0.05`);
    req.wait_seconds = Math.min(waitTotal, 60);
    const record = jsonFlag("--record"); if (record) req.record = record;
    const into = jsonFlag("--into"); if (into) req.into = into;
    const ikey = flag(["--idempotency-key"]);
    let d = await api(cfg, "POST", "/v1/run", req, { idempotencyKey: ikey && ikey !== true ? ikey : null });
    let waited = Math.min(waitTotal, 60);
    while (!d.done && waited < waitTotal) {  // 202: queued or executing; long-poll until done or the wait budget ends
      const step = Math.min(60, waitTotal - waited);
      console.error(`run ${d.run_id}: ${d.status}, waiting up to ${step}s more…`);
      d = await api(cfg, "GET", `/v1/runs/${d.run_id}?wait=${step}`);
      waited += step;
    }
    if (!d.done) console.error(`run ${d.run_id} is still ${d.status}. Poll it: routergrowth runs get ${d.run_id} --wait 60`);
    const dest = flag(["-o", "--output"]);
    if (dest && dest !== true) { writeFileSync(dest, JSON.stringify(d, null, 2) + "\n"); console.log(`Result written to ${dest}${d.status ? ` (${d.status}${d.billing && d.billing.charged != null ? `, charged $${d.billing.charged}` : ""})` : ""}`); }
    if (wantsJson() || !(dest && dest !== true)) out(d);
    console.error(`run ${d.run_id}: ${d.status} via ${d.provider}${d.endpoint ? " " + d.endpoint : ""} · charged $${d.billing.charged ?? "0"} (${d.endpoint ? "estimate" : "quoted"} $${d.billing.quoted})`);
    if (d.status === "blocked" && d.controls) console.error(`blocked by ${d.controls.map((c) => c.control).join(", ")}: adjust it with routergrowth guard`);
    if (d.source) console.error(`answered from table ${d.source.table} (row ${d.source.key}, saved ${d.source.saved_at.slice(0, 10)}): free; --fresh buys it again`);
    if (d.table) console.error(`table: ${JSON.stringify(d.table)}`);
    printNextSteps(d.next_steps);
    return;
  }

  if (cmd === "batch" || cmd === "batch-run") {
    // one /v1/run per input, like MCP batch_run: item keys are <key>:<index>, so a rerun replays instead of billing again
    const c = flag(["-c", "--capability"]);
    const inputFile = flag(["--input-file", "-f"]);
    const text = inputFile && inputFile !== true ? readFileSync(inputFile, "utf8") : flag(["-i", "--input"]);
    let inputs;
    if (text && text !== true) {
      try { inputs = JSON.parse(text); } catch {
        try { inputs = text.split(/\r?\n/).filter((l) => l.trim()).map((l) => JSON.parse(l)); } catch { die("Inputs are neither a JSON array nor JSON lines."); }
      }
    }
    const totalCap = flag(["--max-total-cost"]);
    if (!c || c === true || !Array.isArray(inputs) || !totalCap || totalCap === true) {
      die(`Usage: routergrowth batch -c contact.find (-i '[{...},{...}]' | --input-file rows.json) --max-total-cost 2 [--max-cost X] [--prefer P] [--idempotency-key K] [-w|--wait [SECONDS]] [-o out.json]`);
    }
    if (!inputs.length || inputs.length > 200 || !inputs.every((i) => i && typeof i === "object" && !Array.isArray(i))) die("Inputs must be 1 to 200 JSON objects, one per run.");
    const routing = routingFlags();
    if (!routing.max_cost) {  // the waterfall's ceiling, so every provider gets its try
      const d = await api(cfg, "POST", "/v1/inspect", { capability: c });
      const prices = (d.offers || []).filter((o) => o.executable).map((o) => Number(o.price.amount));
      routing.max_cost = d.waterfall?.max_cost_for_all?.amount ?? (prices.length ? String(Math.max(...prices)) : undefined);
      if (!routing.max_cost) die(`No executable provider quotes ${c} right now: check routergrowth inspect -c ${c}.`);
      console.error(`max cost per input: $${routing.max_cost} (inspect's waterfall.max_cost_for_all)`);
    }
    const perItem = micro(routing.max_cost), cap = micro(totalCap);
    if (!(perItem > 0) || !(cap > 0)) die("--max-cost and --max-total-cost must be positive USD amounts, e.g. --max-total-cost 2.");
    if (perItem * inputs.length > cap) {
      die(`The batch can reserve up to $${fromMicro(perItem * inputs.length)} (${inputs.length} x $${routing.max_cost}), above --max-total-cost $${totalCap}. Nothing was submitted: lower the item count or raise the total cap.`);
    }
    const record = jsonFlag("--record"), into = jsonFlag("--into");
    if (record && (typeof record.table !== "string" || !Array.isArray(record.keys) || record.keys.length !== inputs.length)) {
      die("--record on a batch is {table, keys: [one row key per input, same order], set, save, on_miss}.");
    }
    const shared = record ? Object.fromEntries(["set", "save", "on_miss"].filter((k) => record[k] != null).map((k) => [k, record[k]])) : {};
    const ikey = flag(["--idempotency-key"]);
    const key = ikey && ikey !== true ? ikey : `cli-batch-${randomBytes(6).toString("hex")}`;
    const waitTotal = waitSeconds();
    console.error(`batch ${key}: ${inputs.length} run(s) of ${c}, up to $${routing.max_cost} each, $${totalCap} in all`);

    const BLOCKING = ["suppressed", "repeat_touch", "opted_out"];  // a blocked recipient stops its own item, not the batch
    let failure = null;
    const submitted = await pool(inputs, 4, async (input, i) => {
      if (failure) return null;
      const req = { capability: c, input, routing, wait_seconds: 0 };
      if (record) req.record = { table: record.table, key: record.keys[i], ...shared };
      if (into) req.into = into;
      const d = await api(cfg, "POST", "/v1/run", req, { idempotencyKey: `${key}:${i}`, soft: true });
      if (!d.api_error) return d;
      if (BLOCKING.includes(d.api_error.code) && d.api_error.details?.run_id) {
        return { run_id: d.api_error.details.run_id, status: "blocked", done: true, error: { code: d.api_error.code, message: d.api_error.message } };
      }
      failure = failure || { index: i, http_status: d.http_status, ...d.api_error };
      return null;
    });
    const deadline = Date.now() + waitTotal * 1000;
    const items = (await pool(submitted, 4, async (d) => {
      while (d && !d.done && Date.now() < deadline) {
        d = await api(cfg, "GET", `/v1/runs/${d.run_id}?wait=${Math.min(60, Math.ceil((deadline - Date.now()) / 1000))}`);
      }
      return d;
    })).filter(Boolean);

    const steps = mergeSteps(items.map((it) => { const s = it.next_steps; delete it.next_steps; return s; }));
    const counts = {};
    for (const it of items) counts[it.status] = (counts[it.status] || 0) + 1;
    const charged = items.reduce((sum, it) => sum + micro(it.billing && it.billing.charged), 0);
    const result = {
      done: !failure && items.length === inputs.length && items.every((it) => it.done), count: items.length, counts,
      billing: { currency: "USD", charged: fromMicro(charged), max_total_cost: String(totalCap) },
      idempotency_key: key, run_ids: items.map((it) => it.run_id), items,
      ...(steps.length ? { next_steps: steps } : {}), ...(failure ? { error: failure } : {}),
    };
    const dest = flag(["-o", "--output"]);
    if (dest && dest !== true) { writeFileSync(dest, JSON.stringify(result, null, 2) + "\n"); console.log(`Result written to ${dest}`); }
    if (wantsJson() || !(dest && dest !== true)) out(result);
    console.error(`batch ${key}: ${items.length} of ${inputs.length} run(s) · ${Object.entries(counts).map(([k, v]) => `${k} ${v}`).join(", ") || "none"} · charged $${result.billing.charged} (cap $${totalCap})`);
    const pending = items.filter((it) => !it.done).length;
    if (pending) console.error(`${pending} still running: rerun the same command with --idempotency-key ${key} --wait 120 to collect them (submitted runs replay, nothing is charged twice)`);
    printNextSteps(steps);
    if (failure) {
      die(`stopped at input ${failure.index}: API error ${failure.http_status}: ${failure.code || "unknown"}: ${failure.message}\nFix it and rerun with --idempotency-key ${key}: submitted runs replay, nothing is charged twice.`);
    }
    return;
  }

  if (cmd === "watch") {
    const waitTotal = waitSeconds();
    // 202 while the watch's run is still going: long-poll the watch until it is done or the wait budget ends
    const settle = async (d) => {
      let waited = Math.min(waitTotal, 60);
      while (d.run && !d.run.done && waited < waitTotal) {
        const step = Math.min(60, waitTotal - waited);
        console.error(`watch ${d.watch.watch_id}: run ${d.run.run_id} ${d.run.status}, waiting up to ${step}s more…`);
        d = await api(cfg, "GET", `/v1/watch/${encodeURIComponent(d.watch.watch_id)}?wait=${step}`);
        waited += step;
      }
      return printWatch(d);
    };
    if (sub === "refresh") {
      const id = argv[2] && !argv[2].startsWith("-") ? argv[2] : undefined;
      if (!id) die("Usage: routergrowth watch refresh WATCH_ID [-w|--wait [SECONDS]] [-j]");
      return settle(await api(cfg, "POST", `/v1/watch/${encodeURIComponent(id)}/refresh?wait=${Math.min(waitTotal, 60)}`));
    }
    const req = runRequest(`Usage: routergrowth watch -c CAPABILITY -i '{...}' [--name N] [--prefer P] [--max-cost X] [-w|--wait [SECONDS]]\n       routergrowth watch -p PROVIDER -e ENDPOINT -i '{...}' [--query '{...}'] [--path '{...}'] [--name N] --max-cost X\n       routergrowth watch refresh WATCH_ID`);
    req.wait_seconds = Math.min(waitTotal, 60);
    const name = flag(["--name"]); if (name && name !== true) req.name = name;
    const into = jsonFlag("--into"); if (into) req.into = into;
    return settle(await api(cfg, "POST", "/v1/watch", req));
  }

  if (cmd === "watches") {
    if (sub === "get" || sub === "delete") {
      const id = argv[2] && !argv[2].startsWith("-") ? argv[2] : undefined;
      if (!id) die(`Usage: routergrowth watches ${sub} WATCH_ID${sub === "get" ? " [--wait 60] [-j]" : ""}`);
      if (sub === "delete") return out(await api(cfg, "DELETE", `/v1/watch/${encodeURIComponent(id)}`));
      const w = parseInt(flag(["--wait"], 0), 10) || 0;
      return printWatch(await api(cfg, "GET", `/v1/watch/${encodeURIComponent(id)}${w ? `?wait=${Math.min(w, 120)}` : ""}`));
    }
    const d = await api(cfg, "GET", `/v1/watch?limit=${flag(["-n", "--limit"], 50)}`);
    if (wantsJson()) return out(d);
    table(d.items.map((w) => ({
      watch_id: w.watch_id, name: (w.name || "").slice(0, 28), query: w.capability || `${w.provider} ${w.endpoint}`, records: w.records, runs: w.runs,
      last_change: w.last_changes ? `+${w.last_changes.new} ~${w.last_changes.changed} -${w.last_changes.removed}` : "", last_run: (w.last_run_at || "").slice(0, 16),
    })), ["watch_id", "name", "query", "records", "runs", "last_change", "last_run"]);
    return;
  }

  if (cmd === "tables") {
    const name = sub && !sub.startsWith("-") ? sub : undefined;
    if (name === "drop") {
      const t = argv[2];
      if (!t || t.startsWith("-")) die("Usage: routergrowth tables drop NAME --confirm");
      if (!hasFlag(["--confirm"])) die(`Dropping '${t}' deletes its rows for good. Add --confirm once you are sure.`);
      return out(await api(cfg, "DELETE", `/v1/tables/${encodeURIComponent(t)}?confirm=true`));
    }
    if (name === "create" || name === "edit") {
      const t = argv[2];
      const usage = name === "create"
        ? "Usage: routergrowth tables create NAME [--key auto|domain|email|linkedin|phone|handle|field:NAME] [--title T] [--description D] [--columns a,b]"
        : "Usage: routergrowth tables edit NAME [--title T] [--description D] [--columns a,b] [--rename NEW]";
      if (!t || t.startsWith("-")) die(usage);
      const value = (n) => { const v = flag([n]); return v && v !== true ? String(v) : undefined; };
      const cols = value("--columns");
      let columns;
      if (cols && cols.trim().startsWith("[")) { try { columns = JSON.parse(cols); } catch { die("--columns is not valid JSON."); } }
      else if (cols) columns = cols.split(",").map((x) => x.trim()).filter(Boolean);
      // undefined fields drop out of the JSON: PATCH changes only what it receives
      const body = name === "create"
        ? { name: t, key: value("--key"), title: value("--title"), description: value("--description"), columns }
        : { title: value("--title"), description: value("--description"), columns, rename: value("--rename") };
      if (name === "edit" && Object.values(body).every((v) => v === undefined)) die(usage);
      const d = await api(cfg, name === "create" ? "POST" : "PATCH", name === "create" ? "/v1/tables" : `/v1/tables/${encodeURIComponent(t)}`, body);
      if (wantsJson()) return out(d);
      console.log(`${d.table}: key ${d.key}${d.title ? ` · ${d.title}` : ""}${d.description ? ` · ${d.description}` : ""}`);
      if (d.columns && d.columns.length) console.log(`columns: ${d.columns.join(", ")}`);
      return;
    }
    if (!name) {
      const d = await api(cfg, "GET", "/v1/tables");
      if (wantsJson()) return out(d);
      table(d.items.map((t) => ({ table: t.table, rows: t.rows, by_status: Object.entries(t.by_status).map(([k, v]) => `${k} ${v}`).join(", "),
        updated: (t.updated_at || "").slice(0, 16), description: (t.description || "").slice(0, 48) })), ["table", "rows", "by_status", "updated", "description"]);
      console.error(`quota: ${d.quota.rows} of ${d.quota.max_rows} rows, ${d.quota.tables} of ${d.quota.max_tables} tables (${d.quota.plan})`);
      for (const h of d.hints || []) console.error(h);
      return;
    }
    const d = await api(cfg, "GET", `/v1/tables/${encodeURIComponent(name)}`);
    if (wantsJson()) return out(d);
    console.log(`${d.table}: ${d.rows} rows, key ${d.key}${d.description ? ` · ${d.description}` : ""}`);
    console.log(`by status: ${Object.entries(d.by_status).map(([k, v]) => `${k} ${v}`).join(", ") || "(empty)"} · due now: ${d.due}`);
    console.log(`columns: ${d.columns.map((c) => `${c.name} (${c.filled})`).join(", ")}`);
    table(d.sample.map((r) => ({ key: r.key, status: r.status, touches: r.touches, next_at: (r.next_at || "").slice(0, 16), suppressed: r.suppressed ? "yes" : "" })),
          ["key", "status", "touches", "next_at", "suppressed"]);
    return;
  }

  if (cmd === "rows") {
    const verbs = ["upsert", "update", "delete", "import", "export"];
    const verb = verbs.includes(sub) ? sub : "query";
    const name = verb === "query" ? sub : argv[2];
    if (!name || name.startsWith("-")) die("Usage: routergrowth rows NAME [--status S] [--due] [--where 'JSON'] | rows upsert|update|delete|import|export NAME ...");
    const base = `/v1/tables/${encodeURIComponent(name)}`;
    const parseArg = (names) => { const v = flag(names); if (!v || v === true) return undefined; try { return JSON.parse(v); } catch { die(`${names[0]} is not valid JSON.`); } };
    const list = (names) => { const v = flag(names); return v && v !== true ? String(v).split(",").map((x) => x.trim()).filter(Boolean) : undefined; };
    if (verb === "query") {
      const body = { status: list(["--status", "-s"]), where: parseArg(["--where"]), fields: list(["--fields"]),
                     order: (flag(["--order"]) !== true && flag(["--order"])) || undefined, limit: parseInt(flag(["-n", "--limit"], 50), 10),
                     cursor: (flag(["--cursor"]) !== true && flag(["--cursor"])) || undefined };
      if (hasFlag(["--due"])) body.due = true;
      const d = await api(cfg, "POST", `${base}/rows/query`, body);
      if (wantsJson()) return out(d);
      const cols = body.fields || [...new Set(d.rows.flatMap((r) => Object.keys(r.data)))].slice(0, 5);
      table(d.rows.map((r) => ({ key: r.key, status: r.status, ...Object.fromEntries(cols.map((c) => [c, typeof r.data[c] === "object" ? JSON.stringify(r.data[c]).slice(0, 40) : String(r.data[c] ?? "").slice(0, 40)])) })),
            ["key", "status", ...cols]);
      console.error(`${d.count} of ${d.total} rows${d.next_cursor ? ` · next: --cursor ${d.next_cursor}` : ""}`);
      return;
    }
    if (verb === "upsert") {
      let rows = parseArg(["-i", "--input"]);
      const file = flag(["-f", "--file"]);
      if (file && file !== true) { try { rows = JSON.parse(readFileSync(file, "utf8")); } catch { die(`${file} is not a JSON array of rows.`); } }
      if (!Array.isArray(rows)) die("Usage: routergrowth rows upsert NAME -i '[{\"email\":\"a@b.com\"}]' | -f rows.json");
      const body = { rows, mode: flag(["--mode"], "merge") };
      const st = flag(["--status"]); if (st && st !== true) body.status = st;
      const desc = flag(["--description"]); if (desc && desc !== true) body.description = desc;
      return out(await api(cfg, "POST", `${base}/rows`, body));
    }
    if (verb === "update") {
      const set = parseArg(["--set"]);
      if (!set) die("Usage: routergrowth rows update NAME (--keys a,b | --status S -n LIMIT) --set '{\"status\":\"approved\"}' [--if-status S]");
      const body = { set, keys: list(["--keys", "-k"]), status: list(["--status", "-s"]), where: parseArg(["--where"]), if_status: list(["--if-status"]) };
      const n = flag(["-n", "--limit"]); if (n && n !== true) body.limit = parseInt(n, 10);
      if (hasFlag(["--due"])) body.due = true;
      return out(await api(cfg, "PATCH", `${base}/rows`, body));
    }
    if (verb === "delete") {
      const keys = list(["--keys", "-k"]);
      if (!keys) die("Usage: routergrowth rows delete NAME --keys a@b.com,https://linkedin.com/in/x");
      return out(await api(cfg, "POST", `${base}/rows/delete`, { keys }));
    }
    if (verb === "import") {
      const file = argv[3] && !argv[3].startsWith("-") ? argv[3] : flag(["-f", "--file"]);
      if (!file || file === true) die("Usage: routergrowth rows import NAME leads.csv [--status new]");
      const st = flag(["--status"]);
      return out(await api(cfg, "POST", `${base}/import${st && st !== true ? `?status=${encodeURIComponent(st)}` : ""}`, undefined,
                           { raw: { type: "text/csv", body: readFileSync(file, "utf8") } }));
    }
    const d = await api(cfg, "GET", `${base}/export.csv`);
    const csv = d.raw ?? "";
    const dest = flag(["-o", "--output"]);
    if (dest && dest !== true) { writeFileSync(dest, csv); console.error(`${csv.split("\n").filter(Boolean).length - 1} rows written to ${dest}`); return; }
    process.stdout.write(csv);
    return;
  }

  if (cmd === "suppress") {
    const subjects = (argv[2] && !argv[2].startsWith("-") ? argv[2] : "").split(",").map((x) => x.trim()).filter(Boolean);
    if (sub === "add" || sub === "remove") {
      if (!subjects.length) die(`Usage: routergrowth suppress ${sub} a@x.com,x.com,instagram:bob${sub === "add" ? " [--reason unsubscribe]" : ""}`);
      const body = { subjects };
      const pf = flag(["--platform"]); if (pf && pf !== true) body.platform = pf;
      if (sub === "add") { body.reason = flag(["--reason"], "manual"); const note = flag(["--note"]); if (note && note !== true) body.note = note; }
      return out(await api(cfg, "POST", sub === "add" ? "/v1/suppressions" : "/v1/suppressions/remove", body));
    }
    const params = new URLSearchParams({ limit: String(flag(["-n", "--limit"], 50)) });
    const kind = flag(["--kind"]); if (kind && kind !== true) params.set("kind", kind);
    const reason = flag(["--reason"]); if (reason && reason !== true) params.set("reason", reason);
    const d = await api(cfg, "GET", `/v1/suppressions?${params}`);
    if (wantsJson()) return out(d);
    table(d.items.map((s) => ({ kind: s.kind, value: s.value, reason: s.reason, since: (s.created_at || "").slice(0, 10) })), ["kind", "value", "reason", "since"]);
    console.error(`${d.count} of ${d.total}`);
    return;
  }

  if (cmd === "features") {
    const on = flag(["--enable"]), off = flag(["--disable"]);
    const name = on && on !== true ? on : off && off !== true ? off : null;
    if (on || off) {
      if (name !== "tables") die("Usage: routergrowth features --enable tables | --disable tables");
      const d = await api(cfg, "POST", "/v1/features", { tables: !!on });
      if (wantsJson()) return out(d);
      console.log(d.note || `tables ${d.tables.enabled ? "on" : "off"}`);
      return;
    }
    const d = await api(cfg, "GET", "/v1/features");
    if (wantsJson()) return out(d);
    for (const [k, v] of Object.entries(d)) console.log(`${k}: ${v.enabled ? (v.enabled_at ? `on since ${v.enabled_at.slice(0, 10)}` : "on") : "off"} · ${v.description}`);
    return;
  }

  if (cmd === "outbound-guard") {
    const days = flag(["--days"]);
    if (days && days !== true) return out(await api(cfg, "POST", "/v1/outbound-guard", { repeat_touch_days: parseInt(days, 10) }));
    const g = await api(cfg, "GET", "/v1/outbound-guard");
    console.log(g.note);
    return;
  }

  if (cmd === "runs") {
    if (sub === "get") {
      const id = flag(["-r", "--run-id"]) || (argv[2] && !argv[2].startsWith("-") ? argv[2] : undefined);
      if (!id || id === true) die("Usage: routergrowth runs get <run_id>|-r <run_id> [--wait 60] [-o out.json]");
      const w = parseInt(flag(["--wait"], 0), 10);
      const d = await api(cfg, "GET", `/v1/runs/${id}${w ? `?wait=${Math.min(w, 120)}` : ""}`);
      const dest = flag(["-o", "--output"]);
      if (dest && dest !== true) { writeFileSync(dest, JSON.stringify(d, null, 2) + "\n"); console.log(`Result written to ${dest}${d.status ? ` (${d.status}${d.billing && d.billing.charged != null ? `, charged $${d.billing.charged}` : ""})` : ""}`); }
      if (wantsJson() || !(dest && dest !== true)) out(d);
      return;
    }
    if (sub === "stop") {
      const id = flag(["-r", "--run-id"]) || (argv[2] && !argv[2].startsWith("-") ? argv[2] : undefined);
      if (!id || id === true) die("Usage: routergrowth runs stop <run_id>|-r <run_id>");
      return out(await api(cfg, "POST", `/v1/runs/${id}/cancel`));
    }
    const params = new URLSearchParams({ limit: String(flag(["-n", "--limit"], 20)) });
    for (const [names, param] of [[["--status", "-s"], "status"], [["-c", "--capability"], "capability"], [["-p", "--provider"], "provider"], [["-e", "--endpoint"], "endpoint"]]) {
      const v = flag(names); if (v && v !== true) params.set(param, v);
    }
    const d = await api(cfg, "GET", `/v1/runs?${params}`);
    if (wantsJson()) return out(d);
    table(d.items.map((r) => ({
      run_id: r.run_id, status: r.status, capability: r.capability || (r.endpoint ? `raw ${r.endpoint}` : ""),
      provider: r.provider ?? "", charged: r.billing.charged != null ? `$${r.billing.charged}` : "",
      when: r.created_at.slice(0, 19),
    })), ["run_id", "status", "capability", "provider", "charged", "when"]);
    return;
  }

  if (cmd === "history") {
    const file = flag(["--file", "-f"]);
    const kind = flag(["--kind", "-k"]);
    const kindParam = kind && kind !== true ? kind : undefined;
    if (file && file !== true) {
      const subjects = readFileSync(file, "utf8").split(/\r?\n/).map((l) => l.trim()).filter(Boolean);
      if (!subjects.length) die(`No subjects in ${file}: one identifier per line.`);
      const d = await api(cfg, "POST", "/v1/history", { subjects, kind: kindParam });
      if (wantsJson()) return out(d);
      table(d.items.map((r) => ({
        subject: r.subject.query, kind: r.subject.kind ?? "", seen: r.seen ? "yes" : "no",
        runs: r.count, contacted: r.contacted ? `yes (${r.last_touch.channel} ${r.last_touch.created_at.slice(0, 10)})` : "no",
        reusable: r.reusable && r.reusable.length ? `${r.reusable[0].capability} ${r.reusable[0].run_id}` : (r.error || ""),
      })), ["subject", "kind", "seen", "runs", "contacted", "reusable"]);
      console.error(`${d.unseen} of ${d.count} subjects unseen · ${d.contacted} already contacted`);
      return;
    }
    const subject = argv[1] && !argv[1].startsWith("-") ? argv[1] : flag(["-s", "--subject"]);
    if (!subject || subject === true) die("Usage: routergrowth history <subject> [--kind email|domain|linkedin|url|handle|phone|text] [-n LIMIT] [-j]\n       routergrowth history --file subjects.txt");
    const params = new URLSearchParams({ q: subject, limit: String(flag(["-n", "--limit"], 50)) });
    if (kindParam) params.set("kind", kindParam);
    const d = await api(cfg, "GET", `/v1/history?${params}`);
    if (wantsJson()) return out(d);
    console.log(`${d.subject.kind} ${d.subject.normalized}: ${d.count} run(s) on record${d.truncated ? " (truncated)" : ""} · charged $${d.charged}`);
    table(d.items.map((r) => ({
      run_id: r.run_id, status: r.status, capability: r.capability || (r.endpoint ? `raw ${r.endpoint}` : ""),
      provider: r.provider ?? "", touch: r.touch ?? "", charged: r.charged != null ? `$${r.charged}` : "",
      matched: r.matched.map((m) => `${m.in}.${m.path}`).join(" "), when: r.created_at.slice(0, 19),
    })), ["run_id", "status", "capability", "provider", "touch", "charged", "matched", "when"]);
    for (const h of d.hints) console.error(h);
    return;
  }

  if (cmd === "events") {
    const value = (names) => { const v = flag(names); return v && v !== true ? String(v) : undefined; };
    const cursorFile = value(["--cursor-file"]);
    let after = value(["--after"]);
    if (!after && cursorFile && existsSync(cursorFile)) after = readFileSync(cursorFile, "utf8").trim() || undefined;
    const params = new URLSearchParams({ limit: String(flag(["-n", "--limit"], 50)) });
    if (after) params.set("after", after);
    else if (value(["--since"])) params.set("since", value(["--since"]));
    if (value(["--types", "-t"])) params.set("types", value(["--types", "-t"]));
    const d = await api(cfg, "GET", `/v1/events?${params}`);
    // the cursor only moves once the events are safely out: printed, or written to -o
    const dest = value(["-o", "--output"]);
    if (dest) writeFileSync(dest, JSON.stringify(d, null, 2) + "\n");
    if (wantsJson()) out(d);
    else if (!dest) {
      const who = (e) => { const x = e.data || {}; return String((x.from && (x.from.identifier || x.from)) || x.sender_name || x.name || (x.recipients || []).join(", ") || x.status || ""); };
      const what = (e) => { const x = e.data || {}; return String(x.subject || x.text || x.type || x.reason || x.profile_url || x.next_step || "").replace(/\s+/g, " ").slice(0, 60); };
      table(d.items.map((e) => ({ when: e.created_at.slice(0, 19), type: e.type, on: (e.data || {}).inbox || (e.data || {}).account || "",
                                  who: who(e).slice(0, 40), what: what(e), event_id: e.id })), ["when", "type", "on", "who", "what", "event_id"]);
    }
    if (cursorFile && d.next_after) writeFileSync(cursorFile, d.next_after + "\n");
    const next = d.next_after ? (cursorFile ? ` · cursor saved to ${cursorFile}` : ` · next: --after ${d.next_after}`) : "";
    console.error(`${d.count} event(s)${dest ? ` written to ${dest}` : ""}${d.has_more ? " · more waiting, run again" : ""}${next}`);
    return;
  }

  die(`Unknown command '${cmd}'. Run: routergrowth help`);
}

main().catch((e) => die(e.stack || String(e)));
