import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "../cloudflare/mcp.js";
import { verifyAccess } from "../cloudflare/auth.js";
import { readFileSync } from "node:fs";
import { MAX_RUN_MS, Runs, SCHEDULE, STATUS_KEY, runProblems } from "../cloudflare/runs.js";

function mockEnv() {
  const store = new Map();
  const calls = [];
  const state = {
    async get(key) {
      if (!store.has(key)) return null;
      const value = store.get(key);
      return { async text() { return value; }, async json() { return JSON.parse(value); } };
    },
    async put(key, value) { store.set(key, value); },
    async delete(key) { store.delete(key); },
  };
  const env = {
    STATE: state,
    EFT_CONTAINER: { getByName: () => ({ async fetch(url) { calls.push(String(url)); return Response.json({ status: "started" }); } }) },
  };
  return { env, store, calls };
}

test("MCP exposes annotated read and write tools", () => {
  const { env } = mockEnv();
  const server = createServer(env);
  const tools = server._registeredTools;
  assert.deepEqual(Object.keys(tools).sort(), [
    "action_results", "applications", "queue_action", "replies", "report", "resume_sending",
    "run", "set_answer_override", "stop_sending", "summary",
  ]);
  assert.equal(tools.summary.annotations.readOnlyHint, true);
  assert.equal(tools.run.annotations.destructiveHint, true);
  assert.equal(tools.stop_sending.annotations.idempotentHint, true);
});

test("set_answer_override validates keys and writes control/answer_overrides.json", async () => {
  const { env, store } = mockEnv();
  const server = createServer(env);
  const handler = server._registeredTools.set_answer_override.handler;
  const invalid = await handler({ section: "profile", key: "cv_pdf", value: "x" });
  assert.equal(invalid.isError, true);
  const good = await handler({ section: "answers", key: "salary_expectation_gbp", value: 90000 });
  assert.equal(good.isError, undefined);
  assert.deepEqual(JSON.parse(store.get("control/answer_overrides.json")), { answers: { salary_expectation_gbp: 90000 } });
});

test("queue_action gates apply_job and writes a command object", async () => {
  const { env, store, calls } = mockEnv();
  const server = createServer(env);
  const handler = server._registeredTools.queue_action.handler;
  const denied = await handler({ action: "apply_job", job_id: "reed:1" });
  assert.equal(denied.isError, true);
  const ok = await handler({ action: "dry_run_job", job_id: "reed:1" });
  assert.equal(ok.isError, undefined);
  const keys = [...store.keys()].filter((k) => k.startsWith("control/commands/"));
  assert.equal(keys.length, 1);
  assert.equal(JSON.parse(store.get(keys[0])).action, "dry_run_job");
  assert.match(calls[0], /mode=actions/);
});

test("stop_sending writes control/STOP and resume_sending deletes it", async () => {
  const { env, store } = mockEnv();
  const server = createServer(env);
  await server._registeredTools.stop_sending.handler({});
  assert.equal(store.has("control/STOP"), true);
  await server._registeredTools.resume_sending.handler({});
  assert.equal(store.has("control/STOP"), false);
});

test("verifyAccess rejects missing and malformed Access tokens", async () => {
  const env = { ACCESS_AUD: "aud", ACCESS_TEAM_DOMAIN: "team.cloudflareaccess.com" };
  assert.equal(await verifyAccess(new Request("https://eft.example.com/mcp"), env), false);
  assert.equal(await verifyAccess(new Request("https://eft.example.com/mcp", { headers: { "Cf-Access-Jwt-Assertion": "bad" } }), env), false);
});

test("verifyAccess refuses a valid token when the team domain or audience is not set", async (t) => {
  const { publicKey, privateKey } = await crypto.subtle.generateKey(
    { name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" },
    true, ["sign", "verify"],
  );
  const jwk = { ...(await crypto.subtle.exportKey("jwk", publicKey)), kid: "k1" };
  t.mock.method(globalThis, "fetch", async () => Response.json({ keys: [jwk] }));
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const signed = encode({ alg: "RS256", kid: "k1" }) + "." + encode({ aud: "aud", exp: Math.floor(Date.now() / 1000) + 60 });
  const signature = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", privateKey, new TextEncoder().encode(signed));
  const request = new Request("https://eft.example.com/", {
    headers: { "Cf-Access-Jwt-Assertion": signed + "." + Buffer.from(signature).toString("base64url") },
  });
  const full = { ACCESS_AUD: "aud", ACCESS_TEAM_DOMAIN: "team.cloudflareaccess.com" };
  assert.equal(await verifyAccess(request, full), true);
  assert.equal(await verifyAccess(request, { ACCESS_AUD: "aud" }), false);
  assert.equal(await verifyAccess(request, { ACCESS_TEAM_DOMAIN: full.ACCESS_TEAM_DOMAIN }), false);
});

function fakeContainer(env) {
  const storage = new Map();
  const container = {
    running: false, timeouts: [], destroyed: false,
    start() { this.running = true; },
    async setInactivityTimeout(ms) { this.timeouts.push(ms); },
    monitor() { return new Promise((resolve, reject) => { this.exit = (code) => { this.running = false; code ? reject(Object.assign(new Error("exit"), { exitCode: code })) : resolve(); }; }); },
    async destroy() { this.destroyed = true; this.running = false; },
  };
  const ctx = {
    container, alarm: null, pending: null,
    waitUntil(promise) { this.pending = promise; },
    blockConcurrencyWhile(work) { return work(); },
    storage: {
      async get(key) { return storage.get(key); },
      async put(key, value) { storage.set(key, value); },
      async delete(key) { return storage.delete(key); },
      async setAlarm(at) { ctx.alarm = at; },
    },
  };
  const status = () => JSON.parse(env.saved.get(STATUS_KEY));
  return { ctx, container, status };
}

function runsFixture() {
  const { env, store } = mockEnv();
  env.saved = store;
  return { env, ...fakeContainer(env) };
}

test("a run is kept alive by alarms until it ends, and its end is recorded", async (t) => {
  t.mock.method(console, "error", () => {});
  const { env, ctx, container, status } = runsFixture();
  const runs = new Runs(ctx, env);
  await runs.start("all", {});
  assert.equal(status().all.state, "running");
  assert.ok(container.timeouts[0] > 15 * 60 * 1000);
  for (let i = 0; i < 3; i++) {
    ctx.alarm = null;
    await runs.alarm();
    assert.ok(ctx.alarm - Date.now() < 70 * 1000, "the next event comes before the object counts as idle");
  }
  container.exit(0);
  await ctx.pending;
  assert.equal(status().all.state, "ok");
  ctx.alarm = null;
  await runs.alarm();
  assert.equal(ctx.alarm, null);
});

test("a run that failed or vanished is recorded as such", async (t) => {
  t.mock.method(console, "error", () => {});
  const { env, ctx, container, status } = runsFixture();
  await new Runs(ctx, env).start("all", {});
  container.exit(3);
  await ctx.pending;
  assert.match(status().all.reason, /could not restore/);

  await new Runs(ctx, env).start("all", {});
  container.exit(4);
  await ctx.pending;
  assert.match(status().all.reason, /could not store/);

  await new Runs(ctx, env).start("all", {});
  container.exit(5);
  await ctx.pending;
  assert.match(status().all.reason, /could not read its config/);

  await new Runs(ctx, env).start("all", {});
  container.exit(6);
  await ctx.pending;
  assert.match(status().all.reason, /could not store a send record/);

  await new Runs(ctx, env).start("all", {});
  container.running = false; // the object restarted and the container is gone
  await new Runs(ctx, env).alarm();
  assert.equal(status().all.state, "died");
});

test("a restarted object keeps a running container, and a hung one is stopped", async (t) => {
  t.mock.method(console, "error", () => {});
  const { env, ctx, container, status } = runsFixture();
  await new Runs(ctx, env).start("all", {});
  const restarted = new Runs(ctx, env);
  assert.equal(container.timeouts.length, 2);
  const now = Date.now();
  t.mock.method(Date, "now", () => now + MAX_RUN_MS + 1000);
  await restarted.alarm();
  assert.equal(container.destroyed, true);
  assert.equal(status().all.state, "failed");
});

test("runs that failed, never reported or never started are said out loud", () => {
  const now = new Date("2026-12-30T16:00:00Z");
  const run = (started_at, state, reason) => ({ started_at, state, reason });
  assert.deepEqual(runProblems({ all: run("2026-12-30T14:30:05Z", "ok") }, now), []);
  assert.match(runProblems({ all: run("2026-12-30T09:00:05Z", "ok") }, now)[0], /due 2026-12-30 14:30/);
  assert.match(runProblems({ all: run("2026-12-30T14:30:05Z", "died", "stopped without a result") }, now)[0], /stopped without/);
  assert.match(runProblems({ all: run("2026-12-30T09:00:05Z", "running") }, now)[0], /never reported back/);
  assert.match(runProblems({}, now)[0], /No full run/);
  const earlyNextDay = new Date("2026-12-31T08:00:00Z");
  assert.deepEqual(runProblems({ all: run("2026-12-30T14:30:05Z", "ok") }, earlyNextDay), []);
});

test("the expected times are the crons in wrangler.jsonc", () => {
  const config = JSON.parse(readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8"));
  const times = config.triggers.crons.map((cron) => {
    const [minute, hour] = cron.split(" ");
    return hour.padStart(2, "0") + ":" + minute.padStart(2, "0");
  });
  assert.deepEqual(SCHEDULE, times);
});
