import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "../cloudflare/mcp.js";
import { verifyAccess } from "../cloudflare/auth.js";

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
