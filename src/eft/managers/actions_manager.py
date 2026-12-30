"""Manager: consume queued write actions written by the remote MCP (data/commands/*.json)."""

from __future__ import annotations

from datetime import UTC, datetime

from eft.managers import apply_manager, search_manager, tracking_manager
from eft.resource_access import actions_access, job_store


def _key(value: str) -> tuple[str, str]:
    source, _, ext = (value or "").partition(":")
    if not source or not ext:
        raise ValueError("job_id must look like source:ext_id")
    return source, ext


def _run_action(item: dict) -> dict:
    action = item.get("action")
    key = _key(item.get("job_id", "")) if item.get("job_id") else None
    if action == "apply_job":
        if item.get("confirm") is not True:
            raise ValueError("apply_job requires confirm: true")
        runs = apply_manager.submit([key])
        return {"status": runs[0].status, "error": runs[0].error}
    if action == "dry_run_job":
        runs = apply_manager.dry_run([key])
        return {"status": runs[0].status, "error": runs[0].error, "screenshots": runs[0].screenshots}
    if action == "tailor_cv":
        tailored = search_manager.tailor_job(key)
        return {"status": "ok", "pdf_path": tailored.pdf_path}
    if action == "set_outcome":
        outcome = item.get("outcome")
        if outcome not in ("success", "failure"):
            raise ValueError("set_outcome needs outcome success or failure")
        tracking_manager.set_outcome(key, outcome, item.get("outcome_on") or datetime.now(UTC).date().isoformat())
        return {"status": "ok", "outcome": outcome}
    raise ValueError(f"unknown action: {action!r}")


def process_actions(*, store: job_store.JobStore | None = None) -> list[dict]:
    commands = actions_access.read_commands()
    if not commands:
        return []
    old = actions_access.read_results()
    seen = {row.get("id") for row in old if isinstance(row, dict)}
    results = []
    for path, item in commands:
        task_id = item.get("id") or path.stem
        if task_id in seen:
            actions_access.clear_command(path)
            continue
        try:
            results.append({"id": task_id, "action": item.get("action"), "ok": True, **_run_action(item)})
        except Exception as exc:
            results.append({"id": task_id, "action": item.get("action"), "ok": False, "error": str(exc)[:300]})
        actions_access.clear_command(path)
        seen.add(task_id)
    actions_access.write_results((old + results)[-100:])
    return results
