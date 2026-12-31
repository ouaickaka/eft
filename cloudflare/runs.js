// The life of a container run: keep it alive until it ends, record how it ended in R2, and say what is wrong now.
//
// Cloudflare stops a container shortly after its Durable Object goes idle, and container.monitor() or waitUntil hold the
// object for 15 minutes at most: a longer run was killed before it stored its state. The alarm below is an event every
// ALARM_MS, so the object stays; the inactivity timeout covers an object that restarts.

export const STATUS_KEY = "control/run_status.json";
export const SCHEDULE = ["09:00", "14:30"]; // UTC; the same times as the crons in wrangler.jsonc
const ALARM_MS = 30 * 1000;
const INACTIVITY_MS = 20 * 60 * 1000;
export const MAX_RUN_MS = 2 * 60 * 60 * 1000; // a run still going after this is hung: stop it, so the next one can start
const LATE_MS = 10 * 60 * 1000;

// The exit codes run.sh gives a meaning to.
const EXIT_REASONS = {
  3: "could not restore its state: it applied to nothing, and the figures here are from before it",
  4: "could not store its state: the figures here may be old, and applications may be missing from them",
  5: "could not read its config: it did nothing, and the figures here are from before it",
  6: "could not store a send record: it opened no application form and sent none",
};

export async function readStatus(env) {
  const raw = await env.STATE.get(STATUS_KEY);
  return raw ? await raw.json() : {};
}

async function record(env, run, state, reason) {
  try {
    const status = await readStatus(env);
    status[run.mode] = { started_at: run.started_at, state };
    if (state !== "running") status[run.mode].finished_at = new Date().toISOString();
    if (reason) status[run.mode].reason = reason;
    await env.STATE.put(STATUS_KEY, JSON.stringify(status, null, 1));
  } catch (error) {
    console.error("eft run status not stored", error); // the status must never stop a run
  }
}

export class Runs {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.env = env;
    this.watching = null;
    if (ctx.container?.running) {
      ctx.blockConcurrencyWhile(() => ctx.container.setInactivityTimeout(INACTIVITY_MS));
    }
  }

  async start(mode, options) {
    const run = { mode, started_at: new Date().toISOString() };
    await this.ctx.storage.put("run", run);
    await record(this.env, run, "running");
    try {
      this.ctx.container.start(options);
      await this.ctx.storage.setAlarm(Date.now() + ALARM_MS);
      this.watch();
      await this.ctx.container.setInactivityTimeout(INACTIVITY_MS);
    } catch (error) {
      console.error("eft container did not start cleanly", error);
      if (!this.ctx.container.running) await this.finish("failed", "did not start");
    }
  }

  watch() {
    if (this.watching) return;
    const started = this.ctx.storage.get("run"); // whose result this is: a late one must not end the next run
    this.watching = this.ctx.container.monitor().then(
      async () => this.finish("ok", undefined, await started),
      async (error) => {
        console.error("eft container failed", error);
        const code = error?.exitCode;
        const reason = EXIT_REASONS[code] || "finished with a failure" + (code === undefined ? "" : " (exit code " + code + ")");
        return this.finish("failed", reason, await started);
      },
    );
    this.ctx.waitUntil(this.watching);
  }

  async finish(state, reason, of) {
    const run = await this.ctx.storage.get("run");
    if (!run || (of && of.started_at !== run.started_at) || !(await this.ctx.storage.delete("run"))) return;
    this.watching = null;
    await record(this.env, run, state, reason);
  }

  async alarm() {
    const run = await this.ctx.storage.get("run");
    if (!run) return;
    const running = this.ctx.container.running;
    if (Date.now() - Date.parse(run.started_at) > MAX_RUN_MS) {
      await this.finish("failed", "was stopped after 2 hours: the figures here may be from before it");
      if (running) await this.ctx.container.destroy();
      return;
    }
    if (running) this.watch();
    else if (!this.watching) return this.finish("died", "stopped without a result: the figures here may be from before it");
    await this.ctx.storage.setAlarm(Date.now() + ALARM_MS);
  }
}

// The newest scheduled time that should have started a run by now.
function lastDue(now) {
  const due = [0, 1].flatMap((daysAgo) => SCHEDULE.map((time) => {
    const day = new Date(now.getTime() - daysAgo * 24 * 60 * 60 * 1000).toISOString().slice(0, 10);
    return Date.parse(day + "T" + time + ":00Z");
  }));
  return Math.max(...due.filter((at) => at + LATE_MS <= now.getTime()));
}

const when = (iso) => iso.slice(0, 16).replace("T", " ") + " UTC";

// Sentences for the owner. It reads the clock because a run that never happened writes nothing.
export function runProblems(status, now = new Date()) {
  const problems = [];
  const full = status.all;
  for (const [mode, run] of Object.entries(status)) {
    if (mode !== "all" && full && run.started_at < full.started_at) continue;
    const name = "The last " + (mode === "all" ? "full" : mode) + " run (" + when(run.started_at) + ") ";
    if (run.state === "failed" || run.state === "died") problems.push(name + run.reason + ".");
    else if (run.state === "running" && now.getTime() - Date.parse(run.started_at) > MAX_RUN_MS + LATE_MS) {
      problems.push(name + "never reported back: the figures here may be from before it.");
    }
  }
  const due = lastDue(now);
  if (!full) problems.push("No full run has been recorded yet.");
  else if (Date.parse(full.started_at) < due - 60 * 1000) {
    problems.push("No run started for the one due " + when(new Date(due).toISOString()) + ": the figures here are from before it.");
  }
  return problems;
}
