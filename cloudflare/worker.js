import { DurableObject } from "cloudflare:workers";
import { createMcpHandler } from "agents/mcp/server";
import { verifyAccess } from "./auth.js";
import { createServer } from "./mcp.js";
import { dashboard } from "./dashboard.js";
import { Runs, readStatus, runProblems } from "./runs.js";

export class EftContainer extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.runs = new Runs(ctx, env);
  }

  alarm() {
    return this.runs.alarm();
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method !== "POST" || url.pathname !== "/run") {
      return new Response("eft worker", { status: 404 });
    }
    const container = this.ctx.container;
    if (!container) return new Response("no container binding", { status: 500 });
    if (container.running) return Response.json({ status: "already_running" });
    const mode = ["daily", "apply", "all", "actions"].includes(url.searchParams.get("mode"))
      ? url.searchParams.get("mode")
      : "all";
    const env = { EFT_RUN_MODE: mode };
    for (const [key, value] of Object.entries(this.env)) {
      if (typeof value === "string" && !key.startsWith("EFT_UI_")) env[key] = value;
    }
    await this.runs.start(mode, {
      image: container.images.base,
      enableInternet: true,
      instance: { vcpu: 1, memoryMib: 2048, diskMb: 4096 },
      entrypoint: ["/bin/sh", "/app/cloudflare/run.sh"],
      env,
    });
    return Response.json({ status: "started", mode });
  }
}

export default {
  async scheduled(_event, env, ctx) {
    const stub = env.EFT_CONTAINER.getByName("daily");
    ctx.waitUntil(stub.fetch("https://eft.internal/run", { method: "POST" }));
  },
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    // Every request needs Access, whatever the host or path.
    if (!(await verifyAccess(request, env))) {
      return new Response("Cloudflare Access required", { status: 403 });
    }
    if (url.pathname === "/mcp" || url.pathname.startsWith("/mcp/")) {
      return createMcpHandler(() => createServer(env))(request, env, ctx);
    }
    if (url.pathname === "/api/overview") {
      const summaryRaw = await env.STATE.get("data/summary.json");
      const summary = summaryRaw ? await summaryRaw.json() : {};
      const read = async (key) => (await env.STATE.get("data/" + key))?.text() ?? "";
      const reports = {};
      for (const key of ["today.md", "replies.md", "feedback_requests.md", "learning.md"]) {
        reports[key.replace(".md", "")] = await read(key);
      }
      return Response.json({ summary, reports, run_problems: runProblems(await readStatus(env)) });
    }
    if (url.pathname === "/api/run" && request.method === "POST") {
      const mode = ["daily", "apply", "all", "actions"].includes(url.searchParams.get("mode")) ? url.searchParams.get("mode") : "all";
      const response = await env.EFT_CONTAINER.getByName("daily").fetch("https://eft.internal/run?mode=" + mode, { method: "POST" });
      const data = await response.json().catch(() => ({ status: "started" }));
      return Response.json({ ...data, message: data.status === "already_running" ? "A run is already in progress." : "Run started." });
    }
    if (url.pathname === "/") return new Response(dashboard(), { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store" } });
    return new Response("eft worker", { status: 404 });
  },
};
