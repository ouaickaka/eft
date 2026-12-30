import { McpServer } from "@modelcontextprotocol/server";
import { z } from "zod";
import { readStatus, runProblems } from "./runs.js";

export function createServer(env) {
  const server = new McpServer({ name: "eft", version: "1.0.0" });
  const readText = async (key) => (await env.STATE.get("data/" + key))?.text() ?? "";
  const getSummary = async () => {
    const raw = await env.STATE.get("data/summary.json");
    return raw ? await raw.json() : {};
  };
  server.registerTool(
    "summary",
    {
      description: "Application counts, outcomes, reply counts and recent activity, and what is wrong with the runs",
      inputSchema: z.object({}),
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async () => {
      const summary = { run_problems: runProblems(await readStatus(env)), ...(await getSummary()) };
      return { content: [{ type: "text", text: JSON.stringify(summary, null, 2) }] };
    },
  );
  server.registerTool(
    "applications",
    {
      description: "Recent job applications from the latest snapshot",
      inputSchema: z.object({ limit: z.number().int().min(1).max(50).optional() }),
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async ({ limit }) => {
      const rows = ((await getSummary()).recent_applications || []).slice(0, limit || 20);
      return { content: [{ type: "text", text: JSON.stringify(rows, null, 2) }] };
    },
  );
  server.registerTool(
    "replies",
    {
      description: "Recent job replies and their classifications",
      inputSchema: z.object({ limit: z.number().int().min(1).max(50).optional() }),
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async ({ limit }) => {
      const rows = ((await getSummary()).recent_replies || []).slice(0, limit || 20);
      return { content: [{ type: "text", text: JSON.stringify(rows, null, 2) }] };
    },
  );
  server.registerTool(
    "report",
    {
      description: "Read a generated report: today, replies, feedback_requests, learning or shortlist",
      inputSchema: z.object({ name: z.enum(["today", "replies", "feedback_requests", "learning", "shortlist"]) }),
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async ({ name }) => ({ content: [{ type: "text", text: (await readText(name + ".md")) || "Report is empty or not generated yet." }] }),
  );
  server.registerTool(
    "run",
    {
      description: "Start a background run: daily, apply, actions (queued writes only) or all. Apply/all can submit applications.",
      inputSchema: z.object({ mode: z.enum(["daily", "apply", "actions", "all"]).optional() }),
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: false, openWorldHint: true },
    },
    async ({ mode }) => {
      const selected = mode || "all";
      const response = await env.EFT_CONTAINER.getByName("daily").fetch("https://eft.internal/run?mode=" + selected, { method: "POST" });
      const data = await response.json().catch(() => ({ status: "started" }));
      return { content: [{ type: "text", text: JSON.stringify(data) }] };
    },
  );
  server.registerTool(
    "stop_sending",
    {
      description: "Engage the kill switch: the next run will not submit any applications until resume_sending is called",
      inputSchema: z.object({}),
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async () => {
      await env.STATE.put("control/STOP", "");
      return { content: [{ type: "text", text: "STOP engaged. The next run will not submit applications." }] };
    },
  );
  server.registerTool(
    "resume_sending",
    {
      description: "Remove the kill switch so future runs can submit applications again",
      inputSchema: z.object({}),
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async () => {
      await env.STATE.delete("control/STOP");
      return { content: [{ type: "text", text: "STOP removed. Future runs can submit applications." }] };
    },
  );
  server.registerTool(
    "set_answer_override",
    {
      description: "Set or clear a live answer/profile override used by future application runs",
      inputSchema: z.object({
        section: z.enum(["answers", "profile"]),
        key: z.string().regex(/^[A-Za-z0-9_]+$/),
        value: z.union([z.string(), z.number(), z.boolean(), z.null()]),
      }),
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async ({ section, key, value }) => {
      const allowed = section === "answers"
        ? new Set(["right_to_work_uk","needs_sponsorship","notice_period","willing_to_travel","willing_to_relocate","salary_expectation_gbp","driving_licence","ai_notetaker_consent","onsite_ok","production_deployment","salary_expectation_adapt_to_band","salary_expectation_max_band_width_gbp"])
        : new Set(["name","email","phone","location","linkedin","current_company","university","languages"]);
      if (!allowed.has(key)) return { content: [{ type: "text", text: "key not allowed in " + section + ": " + key }], isError: true };
      if ((key === "salary_expectation_gbp" || key === "salary_expectation_max_band_width_gbp") && value !== null && typeof value !== "number") {
        return { content: [{ type: "text", text: key + " must be a number or null" }], isError: true };
      }
      const raw = await env.STATE.get("control/answer_overrides.json");
      const data = raw ? await raw.json() : {};
      data[section] = data[section] || {};
      if (value === null) delete data[section][key];
      else data[section][key] = value;
      await env.STATE.put("control/answer_overrides.json", JSON.stringify(data, null, 1));
      return { content: [{ type: "text", text: JSON.stringify({ section, key, value }) }] };
    },
  );
  server.registerTool(
    "queue_action",
    {
      description: "Queue a job action: apply_job (requires confirm true), dry_run_job, tailor_cv, set_outcome; optionally start it now",
      inputSchema: z.object({
        action: z.enum(["apply_job", "dry_run_job", "tailor_cv", "set_outcome"]),
        job_id: z.string().optional(),
        confirm: z.boolean().optional(),
        outcome: z.enum(["success", "failure"]).optional(),
        start: z.boolean().optional(),
      }),
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: false, openWorldHint: true },
    },
    async ({ action, job_id, confirm, outcome, start }) => {
      if (action === "apply_job" && confirm !== true) {
        return { content: [{ type: "text", text: "apply_job requires confirm: true" }], isError: true };
      }
      const id = crypto.randomUUID();
      await env.STATE.put("control/commands/" + id + ".json", JSON.stringify({ id, action, job_id, confirm, outcome, created_at: new Date().toISOString() }));
      let run = null;
      if (start !== false) {
        const response = await env.EFT_CONTAINER.getByName("daily").fetch("https://eft.internal/run?mode=actions", { method: "POST" });
        run = await response.json().catch(() => ({ status: "started" }));
      }
      return { content: [{ type: "text", text: JSON.stringify({ queued: true, action, job_id, run }) }] };
    },
  );
  server.registerTool(
    "action_results",
    {
      description: "Read recent queued action results",
      inputSchema: z.object({ limit: z.number().int().min(1).max(100).optional() }),
      annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false },
    },
    async ({ limit }) => {
      const raw = await env.STATE.get("control/action_results.json");
      const rows = raw ? await raw.json() : [];
      return { content: [{ type: "text", text: JSON.stringify((Array.isArray(rows) ? rows : []).slice(-(limit || 20)), null, 2) }] };
    },
  );
  return server;
}
