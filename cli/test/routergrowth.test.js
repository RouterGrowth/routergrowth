import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { mkdtemp, readFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { promisify } from "node:util";

const execute = promisify(execFile);
const cli = fileURLToPath(new URL("../bin/routergrowth.js", import.meta.url));

async function withApi(handler, callback) {
  const server = createServer(handler);
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  try {
    return await callback(`http://127.0.0.1:${port}`);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
}

function invoke(apiUrl, args) {
  return execute(process.execPath, [cli, ...args], {
    env: {
      ...process.env,
      ROUTERGROWTH_API_URL: apiUrl,
      ROUTERGROWTH_API_KEY: "rg_test_cli",
    },
  });
}

test("run submits without waiting by default", async () => {
  let requestBody;
  await withApi(async (request, response) => {
    requestBody = await new Promise((resolve) => {
      let body = "";
      request.on("data", (chunk) => { body += chunk; });
      request.on("end", () => resolve(JSON.parse(body)));
    });
    response.writeHead(202, { "content-type": "application/json" });
    response.end(JSON.stringify({
      run_id: "run_test",
      status: "running",
      done: false,
      provider: "apify",
      endpoint: null,
      billing: { quoted: "0.01", charged: null },
    }));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, [
      "run", "-c", "contact.find", "-i", "{}", "--max-cost", "0.01", "-j",
    ]);
    assert.equal(JSON.parse(result.stdout).run_id, "run_test");
  });
  assert.equal(requestBody.wait_seconds, 0);
});

test("run prints next steps as ready commands", async () => {
  await withApi(async (request, response) => {
    request.resume();
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      run_id: "run_test", status: "succeeded", done: true, provider: "icypeas", endpoint: null,
      billing: { quoted: "0.01869", charged: "0.01869" },
      result: { email: "ada@acme.com", status: "catch_all" },
      next_steps: [
        { goal: "verify the address before any send", call: "run", capability: "contact.verify", input: { email: "ada@acme.com" } },
        { goal: "find the work email of the 2 people without one", call: "batch_run", capability: "contact.find", inputs: [{}, {}] },
      ],
    }));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, ["run", "-c", "contact.find", "-i", "{}", "--max-cost", "0.05"]);
    assert.match(result.stderr, /next, verify the address before any send: routergrowth run -c contact.verify -i '\{"email":"ada@acme.com"\}'/);
    assert.match(result.stderr, /next, find the work email of the 2 people without one: routergrowth batch -c contact.find -i '\[\{\},\{\}\]' --max-total-cost USD/);
  });
});

test("next steps keep the routing they name as flags", async () => {
  await withApi(async (request, response) => {
    request.resume();
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      run_id: "run_miss", status: "no_match", done: true, provider: "icypeas", endpoint: null,
      billing: { quoted: "0.01869", charged: "0" }, result: null,
      next_steps: [
        { goal: "rerun with max_cost 0.0812 so every provider tries this input", call: "run", capability: "contact.find",
          input: { first_name: "Ada" }, routing: { max_cost: "0.0812" } },
        { goal: "list the people there", call: "batch_run", capability: "people.search", inputs: [{ company_domains: ["acme.com"] }],
          routing: { prefer: "apollo", strategy: "best value" } },
      ],
    }));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, ["run", "-c", "contact.find", "-i", '{"first_name":"Ada"}', "--max-cost", "0.02"]);
    assert.match(result.stderr, /routergrowth run -c contact.find -i '\{"first_name":"Ada"\}' --max-cost 0\.0812\n/);
    assert.match(result.stderr, /routergrowth batch -c people.search -i '\[\{"company_domains":\["acme.com"\]\}\]' --prefer apollo --strategy 'best value' --max-total-cost USD/);
  });
});

// a fake API: records every request, answers from routes keyed "METHOD /path" (query string dropped)
function recordingApi(routes) {
  const calls = [];
  const handler = async (request, response) => {
    const body = await new Promise((resolve) => {
      let text = "";
      request.on("data", (chunk) => { text += chunk; });
      request.on("end", () => resolve(text ? JSON.parse(text) : undefined));
    });
    const call = { method: request.method, url: request.url, headers: request.headers, body };
    calls.push(call);
    const route = routes[`${request.method} ${request.url.split("?")[0]}`];
    const [status, payload] = route ? route(call, calls) : [404, { error: { code: "not_found", message: request.url } }];
    response.writeHead(status, { "content-type": "application/json" });
    response.end(JSON.stringify(payload));
  };
  return { calls, handler };
}

test("run --prefer keeps the waterfall behind the preferred provider", async () => {
  const { calls, handler } = recordingApi({
    "POST /v1/run": () => [202, { run_id: "run_p", status: "queued", done: false, provider: null, endpoint: null, billing: { quoted: "0.05", charged: null } }],
  });
  await withApi(handler, (apiUrl) => invoke(apiUrl, ["run", "-c", "people.search", "-i", '{"titles":["CTO"]}', "--prefer", "apollo", "--max-cost", "0.2", "-j"]));
  assert.deepEqual(calls[0].body.routing, { provider: "auto", strategy: "best_value", allow_fallback: true, max_cost: "0.2", prefer: "apollo" });
  assert.deepEqual(calls[0].body.input, { titles: ["CTO"] });
});

test("runs passes the status, capability, provider and endpoint filters", async () => {
  const { calls, handler } = recordingApi({ "GET /v1/runs": () => [200, { items: [] }] });
  await withApi(handler, async (apiUrl) => {
    const result = await invoke(apiUrl, ["runs", "--status", "no_match", "-c", "contact.find", "-p", "icypeas", "-n", "5", "-j"]);
    assert.deepEqual(JSON.parse(result.stdout), { items: [] });
  });
  assert.equal(calls[0].url, "/v1/runs?limit=5&status=no_match&capability=contact.find&provider=icypeas");
});

test("batch refuses before submitting when inputs x max-cost exceeds the total cap", async () => {
  const { calls, handler } = recordingApi({});
  await withApi(handler, async (apiUrl) => {
    await assert.rejects(
      invoke(apiUrl, ["batch", "-c", "contact.find", "-i", "[{},{},{}]", "--max-cost", "0.05", "--max-total-cost", "0.1"]),
      (e) => { assert.match(e.stderr, /up to \$0\.15 \(3 x \$0\.05\), above --max-total-cost \$0\.1\. Nothing was submitted/); return true; },
    );
  });
  assert.equal(calls.length, 0);
});

test("batch runs each input under <key>:<index>, waits, sums and merges the next steps", async () => {
  const done = (id, email, charged) => ({
    run_id: id, status: email ? "succeeded" : "no_match", done: true, provider: "icypeas", billing: { quoted: "0.02", charged },
    result: { email }, next_steps: email ? [{ goal: "verify the address before any send", call: "run", capability: "contact.verify", input: { email } }] : [],
  });
  const { calls, handler } = recordingApi({
    "POST /v1/inspect": () => [200, { capability: "contact.find", offers: [], waterfall: { max_cost_for_all: { amount: "0.04", currency: "USD" } } }],
    "POST /v1/run": (call) => {
      const index = Number(call.headers["idempotency-key"].split(":").pop());
      return [202, { run_id: `run_${index}`, status: "queued", done: false, billing: { quoted: "0.02", charged: null } }];
    },
    "GET /v1/runs/run_0": () => [200, done("run_0", "ada@acme.com", "0.02")],
    "GET /v1/runs/run_1": () => [200, done("run_1", null, "0")],
    "GET /v1/runs/run_2": () => [200, done("run_2", "bob@acme.com", "0.03")],
  });
  await withApi(handler, async (apiUrl) => {
    const result = await invoke(apiUrl, ["batch", "-c", "contact.find", "-i", '[{"n":0},{"n":1},{"n":2}]', "--max-total-cost", "1",
                                         "--prefer", "icypeas", "--idempotency-key", "k1", "--wait", "30"]);
    const answer = JSON.parse(result.stdout);
    assert.equal(answer.done, true);
    assert.deepEqual(answer.counts, { succeeded: 2, no_match: 1 });
    assert.equal(answer.billing.charged, "0.05");
    assert.deepEqual(answer.run_ids, ["run_0", "run_1", "run_2"]);
    assert.equal(answer.items[0].next_steps, undefined);
    assert.deepEqual(answer.next_steps, [{ goal: "verify the address before any send", call: "batch_run", capability: "contact.verify",
                                           inputs: [{ email: "ada@acme.com" }, { email: "bob@acme.com" }] }]);
    assert.match(result.stderr, /max cost per input: \$0\.04/);
    assert.match(result.stderr, /batch k1: 3 of 3 run\(s\) · succeeded 2, no_match 1 · charged \$0\.05 \(cap \$1\)/);
    assert.match(result.stderr, /routergrowth batch -c contact.verify -i '\[\{"email":"ada@acme.com"\},\{"email":"bob@acme.com"\}\]'/);
  });
  const runs = calls.filter((c) => c.method === "POST" && c.url === "/v1/run");
  assert.deepEqual(runs.map((c) => c.headers["idempotency-key"]).sort(), ["k1:0", "k1:1", "k1:2"]);
  assert.ok(runs.every((c) => c.body.wait_seconds === 0 && c.body.routing.max_cost === "0.04" && c.body.routing.prefer === "icypeas"));
  assert.deepEqual(runs.map((c) => c.body.input.n).sort(), [0, 1, 2]);
});

test("batch keeps a blocked recipient's run and stops on any other error with the resume key", async () => {
  const { handler } = recordingApi({
    "POST /v1/run": (call) => {
      const index = Number(call.headers["idempotency-key"].split(":").pop());
      if (index === 0) return [409, { error: { code: "suppressed", message: "ada@acme.com is suppressed", details: { run_id: "run_blocked" } } }];
      return [400, { error: { code: "invalid_request", message: "to is required" } }];
    },
  });
  await withApi(handler, async (apiUrl) => {
    await assert.rejects(
      invoke(apiUrl, ["batch", "-c", "email.send", "-i", "[{},{}]", "--max-cost", "0.01", "--max-total-cost", "0.02", "--idempotency-key", "k2"]),
      (e) => {
        const answer = JSON.parse(e.stdout);
        assert.deepEqual(answer.run_ids, ["run_blocked"]);
        assert.equal(answer.done, false);
        assert.equal(answer.error.code, "invalid_request");
        assert.match(e.stderr, /stopped at input 1: API error 400: invalid_request: to is required/);
        assert.match(e.stderr, /rerun with --idempotency-key k2/);
        return true;
      },
    );
  });
});

test("watch saves a named query, refresh reruns it, watches lists, gets and deletes", async () => {
  const watch = { watch_id: "wch_1", name: "acme jobs", capability: "company.jobs", records: 2, runs: 1, key_field: "url",
                  last_run_at: "2026-10-24T10:00:00", last_changes: { new: 1, changed: 0, removed: 0 } };
  const changes = { counts: { records: 2, new: 1, changed: 0, removed: 0, unchanged: 1 }, new: [{ url: "https://acme.com/jobs/1" }], changed: [], removed: [] };
  const answer = { watch, run: { run_id: "run_w", status: "succeeded", done: true, billing: { charged: "0.01" } }, changes };
  const { calls, handler } = recordingApi({
    "POST /v1/watch": () => [201, answer],
    "POST /v1/watch/wch_1/refresh": () => [200, answer],
    "GET /v1/watch": () => [200, { items: [watch] }],
    "GET /v1/watch/wch_1": () => [200, answer],
    "DELETE /v1/watch/wch_1": () => [200, { deleted: "wch_1" }],
  });
  await withApi(handler, async (apiUrl) => {
    const created = await invoke(apiUrl, ["watch", "-c", "company.jobs", "-i", '{"domain":"acme.com"}', "--name", "acme jobs", "--max-cost", "0.1"]);
    assert.match(created.stdout, /wch_1 \(acme jobs\): company\.jobs · 2 record\(s\) keyed on url/);
    assert.match(created.stdout, /changes: new 1, changed 0, removed 0, unchanged 1/);
    assert.match(created.stdout, /acme\.com\/jobs\/1/);
    await invoke(apiUrl, ["watch", "refresh", "wch_1", "--wait", "30"]);
    const listed = await invoke(apiUrl, ["watches"]);
    assert.match(listed.stdout, /wch_1\s+acme jobs\s+company\.jobs\s+2\s+1\s+\+1 ~0 -0/);
    await invoke(apiUrl, ["watches", "get", "wch_1", "--wait", "45", "-j"]);
    await invoke(apiUrl, ["watches", "delete", "wch_1"]);
  });
  assert.deepEqual(calls[0].body, { capability: "company.jobs", input: { domain: "acme.com" }, name: "acme jobs", wait_seconds: 0,
                                    routing: { provider: "auto", strategy: "best_value", allow_fallback: true, max_cost: "0.1" } });
  assert.deepEqual(calls.slice(1).map((c) => `${c.method} ${c.url}`),
                   ["POST /v1/watch/wch_1/refresh?wait=30", "GET /v1/watch?limit=50", "GET /v1/watch/wch_1?wait=45", "DELETE /v1/watch/wch_1"]);
});

test("tables create and edit send only the fields passed", async () => {
  const summary = { table: "creators-fr", key: "handle", title: "Creators", description: null, columns: ["handle", "followers"] };
  const { calls, handler } = recordingApi({
    "POST /v1/tables": () => [201, summary],
    "PATCH /v1/tables/creators-fr": () => [200, summary],
  });
  await withApi(handler, async (apiUrl) => {
    const created = await invoke(apiUrl, ["tables", "create", "creators-fr", "--key", "handle", "--title", "Creators", "--columns", "handle, followers"]);
    assert.match(created.stdout, /creators-fr: key handle · Creators/);
    await invoke(apiUrl, ["tables", "edit", "creators-fr", "--columns", '[{"name":"handle","type":"text"}]', "--rename", "fr-creators"]);
  });
  assert.deepEqual(calls[0].body, { name: "creators-fr", key: "handle", title: "Creators", columns: ["handle", "followers"] });
  assert.deepEqual(calls[1].body, { columns: [{ name: "handle", type: "text" }], rename: "fr-creators" });
});

test("discover supports Monid-compatible -l and -j aliases", async () => {
  let requestBody;
  await withApi(async (request, response) => {
    requestBody = await new Promise((resolve) => {
      let body = "";
      request.on("data", (chunk) => { body += chunk; });
      request.on("end", () => resolve(JSON.parse(body)));
    });
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ items: [], hints: [] }));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, ["discover", "-q", "linkedin people", "-l", "7", "-j"]);
    assert.deepEqual(JSON.parse(result.stdout), { items: [], hints: [] });
  });
  assert.equal(requestBody.limit, 7);
});

test("runs get -o saves a large result without duplicating it to stdout", async () => {
  const directory = await mkdtemp(join(tmpdir(), "routergrowth-cli-"));
  const output = join(directory, "result.json");
  const payload = { run_id: "run_test", status: "succeeded", done: true, result: { rows: [1, 2, 3] } };
  await withApi((_request, response) => {
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify(payload));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, ["runs", "get", "-r", "run_test", "-o", output]);
    assert.match(result.stdout, /^Result written to /);
    assert.doesNotMatch(result.stdout, /"rows"/);
  });
  assert.deepEqual(JSON.parse(await readFile(output, "utf8")), payload);
});

test("history looks one subject up and prints the hints", async () => {
  let url;
  await withApi((request, response) => {
    url = request.url;
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({
      subject: { query: "alex@example.com", kind: "email", normalized: "alex@example.com" },
      count: 1, truncated: false, charged: "0.01", hints: ["Already contacted"],
      items: [{ run_id: "run_1", status: "succeeded", capability: "email.send", provider: "agentmail", touch: "email",
                charged: "0.01", matched: [{ in: "input", path: "to[0]", exact: true }], created_at: "2026-09-07T10:00:00" }],
    }));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, ["history", "alex@example.com", "--kind", "email", "-n", "5"]);
    assert.match(result.stdout, /1 run\(s\) on record/);
    assert.match(result.stdout, /email\.send/);
    assert.match(result.stderr, /Already contacted/);
  });
  assert.equal(url, "/v1/history?q=alex%40example.com&limit=5&kind=email");
});

test("history --file posts one subject per line", async () => {
  const directory = await mkdtemp(join(tmpdir(), "routergrowth-cli-"));
  const file = join(directory, "leads.txt");
  const { writeFile } = await import("node:fs/promises");
  await writeFile(file, "a@example.com\n\n b@example.com \n");
  let requestBody;
  await withApi(async (request, response) => {
    requestBody = await new Promise((resolve) => {
      let body = "";
      request.on("data", (chunk) => { body += chunk; });
      request.on("end", () => resolve(JSON.parse(body)));
    });
    response.writeHead(200, { "content-type": "application/json" });
    response.end(JSON.stringify({ count: 2, seen: 1, unseen: 1, contacted: 0, items: [
      { subject: { query: "a@example.com", kind: "email" }, seen: true, count: 2, contacted: false, reusable: [] },
      { subject: { query: "b@example.com", kind: "email" }, seen: false, count: 0, contacted: false, reusable: [] },
    ] }));
  }, async (apiUrl) => {
    const result = await invoke(apiUrl, ["history", "--file", file]);
    assert.match(result.stderr, /1 of 2 subjects unseen/);
  });
  assert.deepEqual(requestBody.subjects, ["a@example.com", "b@example.com"]);
});

test("events reads from the cursor file and writes the new cursor back", async () => {
  const dir = await mkdtemp(join(tmpdir(), "rg-events-"));
  const cursor = join(dir, "cursor.txt");
  const urls = [];
  const page = (items, next) => JSON.stringify({ items, count: items.length, has_more: false, next_after: next });
  await withApi((request, response) => {
    urls.push(request.url);
    response.writeHead(200, { "content-type": "application/json" });
    response.end(request.url.includes("after=evt_1")
      ? page([], "evt_1")
      : page([{ id: "evt_1", type: "email.received", created_at: "2026-10-03T10:00:02Z",
                data: { inbox: "hello@acme.dev", from: "Jane <jane@example.com>", subject: "Re: quick question" } }], "evt_1"));
  }, async (apiUrl) => {
    const first = await invoke(apiUrl, ["events", "--types", "email.received,email.bounced", "--cursor-file", cursor]);
    assert.match(first.stdout, /email\.received\s+hello@acme\.dev\s+Jane <jane@example\.com>\s+Re: quick question/);
    assert.match(first.stderr, /1 event\(s\) · cursor saved/);
    assert.equal((await readFile(cursor, "utf8")).trim(), "evt_1");
    const second = await invoke(apiUrl, ["events", "--cursor-file", cursor, "-j"]);
    assert.deepEqual(JSON.parse(second.stdout).items, []);
    assert.equal((await readFile(cursor, "utf8")).trim(), "evt_1");
  });
  assert.equal(urls[0], "/v1/events?limit=50&types=email.received%2Cemail.bounced");
  assert.equal(urls[1], "/v1/events?limit=50&after=evt_1");
});

test("batch merges the items' rerun steps with their routing", async () => {
  const miss = (id, first) => ({
    run_id: id, status: "no_match", done: true, provider: "icypeas", billing: { quoted: "0.02", charged: "0" }, result: null,
    next_steps: [{ goal: "rerun with max_cost 0.0812 so every provider tries this input", call: "run", capability: "contact.find",
                   input: { first_name: first }, routing: { max_cost: "0.0812" } }],
  });
  const { handler } = recordingApi({
    "POST /v1/run": (call) => {
      const index = Number(call.headers["idempotency-key"].split(":").pop());
      return [200, miss(`run_${index}`, ["Ada", "Bob"][index])];
    },
  });
  await withApi(handler, async (apiUrl) => {
    const result = await invoke(apiUrl, ["batch", "-c", "contact.find", "-i", '[{"first_name":"Ada"},{"first_name":"Bob"}]',
                                         "--max-cost", "0.02", "--max-total-cost", "0.04"]);
    assert.deepEqual(JSON.parse(result.stdout).next_steps, [{
      goal: "rerun with max_cost 0.0812 so every provider tries this input", call: "batch_run", capability: "contact.find",
      inputs: [{ first_name: "Ada" }, { first_name: "Bob" }], routing: { max_cost: "0.0812" } }]);
    assert.match(result.stderr, /routergrowth batch -c contact.find -i '\[\{"first_name":"Ada"\},\{"first_name":"Bob"\}\]' --max-cost 0\.0812 --max-total-cost USD/);
  });
});

test("guard --off keeps the stored daily limit", async () => {
  const guard = { enabled: true, daily_limit: "40", spent_today: "1.2", remaining_today: "38.8",
                  resets_at: "2026-11-10T00:00:00+00:00", timezone: "UTC", per_run_limit: "2" };
  const { calls, handler } = recordingApi({
    "GET /v1/spend-guard": () => [200, guard],
    "POST /v1/spend-guard": (call) => [200, { ...guard, enabled: call.body.enabled, daily_limit: call.body.daily_limit ?? "25", remaining_today: null }],
  });
  await withApi(handler, async (apiUrl) => {
    const result = await invoke(apiUrl, ["guard", "--off"]);
    assert.equal(JSON.parse(result.stdout).daily_limit, "40");
  });
  assert.deepEqual(calls.map((c) => `${c.method} ${c.url}`), ["GET /v1/spend-guard", "POST /v1/spend-guard"]);
  assert.deepEqual(calls[1].body, { enabled: false, daily_limit: "40" });
});

test("inspect prints the waterfall's max_cost_for_all without -j", async () => {
  const { handler } = recordingApi({
    "POST /v1/inspect": () => [200, {
      capability: "contact.find", description: "Find a work email.", status: "live",
      billing: { unit: "per_match", bill_on_no_match: false },
      input_schema: { type: "object", required: ["first_name"], properties: { first_name: { type: "string" } } },
      offers: [
        { provider: "icypeas", price: { amount: "0.01869" }, provider_status: "live", executable: true, health: { status: "healthy" } },
        { provider: "findymail", price: { amount: "0.0975" }, provider_status: "live", executable: true, health: { status: "healthy" } },
      ],
      waterfall: { providers: ["icypeas", "findymail"], max_cost_for_all: { amount: "0.0975", currency: "USD" },
                   runs_every_provider: true, note: "A miss is not charged." },
    }],
  });
  await withApi(handler, async (apiUrl) => {
    const result = await invoke(apiUrl, ["inspect", "-c", "contact.find"]);
    assert.match(result.stdout, /waterfall: icypeas > findymail \(every live provider tries\)/);
    assert.match(result.stdout, /max_cost_for_all: \$0\.0975: pass it as --max-cost so every provider can try/);
    assert.match(result.stdout, /A miss is not charged\./);
  });
});

test("signup on the hosted API points to the dashboard without calling it", async () => {
  await assert.rejects(
    execute(process.execPath, [cli, "signup", "--email", "ada@acme.com", "--org", "Acme"],
            { env: { ...process.env, ROUTERGROWTH_API_URL: "https://api.routergrowth.com" } }),
    (error) => {
      assert.equal(error.code, 1);
      assert.match(error.stderr, /There is no signup from the CLI on the hosted API/);
      assert.match(error.stderr, /mint a key under Settings > API keys/);
      return true;
    });
});
