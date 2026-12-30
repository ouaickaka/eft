---
name: eft
description: Work on the eft personal automation project: Python job-search pipeline, Cloudflare Worker/Container deployment, private dashboard, Access-protected MCP server, R2 state, and safe write actions.
---

# eft

## Read first
- `README.md` for setup and deployment.
- `cloudflare/worker.js` for the Worker, dashboard, Access JWT verification and MCP tools.
- `cloudflare/run.sh` for the Container entrypoint and R2 state sync.
- `docs/architecture.md` for the Python layer boundaries.

## Boundaries
- Keep personal configuration out of git. `config.toml` is ignored; commit only `config.example.toml`.
- Secrets come from `~/.config/eft/*` locally or `EFT_SECRET_<NAME>` / Cloudflare Worker secrets. Never print or commit them.
- Python layering: `clients` → `managers` → `engines` / `resource_access` → `utilities`. Engines stay pure; resources do I/O.
- Worker never writes SQLite directly. Write actions go through the R2 `control/` prefix and the Container (`eft actions`); never put queued commands or overrides under `data/` because the Container syncs `data/` back.
- Do not submit applications without explicit owner approval. Preserve caps, kill switch (`data/STOP`), duplicate checks and confirmation gates.

## deployment facts
- Domain: a Cloudflare custom domain, set in the ignored `wrangler.local.jsonc`. Access team domain: the `ACCESS_TEAM_DOMAIN` Worker secret.
- Worker MCP endpoint: `https://<your-host>/mcp`; Managed OAuth + email one-time PIN; Worker verifies `Cf-Access-Jwt-Assertion` against `ACCESS_AUD`.
- R2 bucket: `eft-state`; Worker binding `STATE`; Container uses `R2_*` secrets with rclone.
- Container instance must request at least `{ vcpu: 1, memoryMib: 2048, diskMb: 4096 }`; the image needs ≥3000 MB disk.
- Container restores R2 `data/`, runs `eft daily`, capped `eft apply --auto`, `eft actions`, `eft summary`, then syncs back. Browser profile is encrypted separately with `EFT_PROFILE_KEY`.
- Provider selection: `[ai] provider = "auto"` uses OpenCode Go (`opencode` secret, System One `jev-1.14` and `deepseek-v4.1-flash`) when present, else OpenRouter.

## MCP tools
- Read-only: `summary`, `applications`, `replies`, `report`, `action_results`.
- Control: `run`, `stop_sending`, `resume_sending`.
- Write: `set_answer_override` (R2 `control/answer_overrides.json`), `queue_action` (`apply_job`, `dry_run_job`, `tailor_cv`, `set_outcome`) writes per-command objects under `control/commands/`. `apply_job` requires `confirm: true`.
- Add a new tool in `cloudflare/worker.js` inside `createServer`; add annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) and keep output compact.
- New queued action: add handling in `src/eft/managers/actions_manager.py` and keep Worker/CLI validation aligned.

## checks
```sh
export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib
uv run --offline ruff check src tests
uv run --offline pytest -q
uv run --offline eft doctor
node --check cloudflare/worker.js
```
Tests use `config.example.toml` via `tests/conftest.py`; never rely on a local `config.toml`.
For deployment checks: `docker info` (Colima: `colima start`), `npx wrangler deploy --dry-run`, `pi mcp list`, and `curl -i https://<your-host>/mcp` (expect 401 OAuth challenge without auth).
