"""ResourceAccess: per-command queue files for MCP write actions."""

from __future__ import annotations

import json
from pathlib import Path

from eft.utilities import config

COMMANDS_DIR = "commands"
RESULTS_FILE = "action_results.json"


def command_dir() -> Path:
    return config.DATA_DIR / COMMANDS_DIR


def read_commands() -> list[tuple[Path, dict]]:
    folder = command_dir()
    if not folder.exists():
        return []
    found = []
    for path in sorted(folder.glob("*.json")):
        try:
            found.append((path, json.loads(path.read_text())))
        except Exception:
            path.unlink(missing_ok=True)
    return found


def clear_command(path: Path) -> None:
    path.unlink(missing_ok=True)


def read_results() -> list[dict]:
    path = config.DATA_DIR / RESULTS_FILE
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_results(rows: list[dict]) -> None:
    (config.DATA_DIR / RESULTS_FILE).write_text(json.dumps(rows, indent=1) + "\n")
