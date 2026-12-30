"""Queued MCP write actions: processed once, duplicates skipped, results persisted."""

from __future__ import annotations

import json

from eft.managers import actions_manager


def test_actions_are_processed_once_and_duplicates_are_skipped(data_dir):
    commands = data_dir / "commands"
    commands.mkdir(parents=True)
    (commands / "a.json").write_text(json.dumps({"id": "a", "action": "dry_run_job", "job_id": "reed:1"}))
    calls = []
    original = actions_manager._run_action
    actions_manager._run_action = lambda item: calls.append(item["id"]) or {"status": "ok"}
    try:
        first = actions_manager.process_actions()
        assert [r["id"] for r in first] == ["a"] and calls == ["a"]
        (commands / "a.json").write_text(json.dumps({"id": "a", "action": "dry_run_job", "job_id": "reed:1"}))
        second = actions_manager.process_actions()
        assert second == [] and calls == ["a"]
        assert not (commands / "a.json").exists()
    finally:
        actions_manager._run_action = original
