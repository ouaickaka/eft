"""Small deployment health checks for `eft doctor` and Cloudflare debugging."""

from __future__ import annotations

import os
import shutil

from eft.utilities import config


def checks() -> list[tuple[str, bool, str]]:
    """(name, ok, detail) rows. Never prints secret values."""
    rows: list[tuple[str, bool, str]] = []
    rows.append(("config", config.CONFIG_FILE.exists() or bool(os.environ.get("EFT_CONFIG_TOML")), str(config.CONFIG_FILE)))
    required = ("name", "email", "phone", "location", "linkedin")
    missing = [key for key in required if not str(config.PROFILE_FIELDS.get(key, "")).strip()]
    rows.append(("profile", not missing, "complete" if not missing else f"missing: {', '.join(missing)}"))
    for secret in ("openrouter", "opencode", "icloud"):
        rows.append((f"secret:{secret}", config.read_secret(secret) is not None, "set" if config.read_secret(secret) else "missing"))
    rows.append(("cv", config.CV_MARKDOWN.exists(), str(config.CV_MARKDOWN)))
    try:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        writable = os.access(config.DATA_DIR, os.W_OK)
    except OSError:
        writable = False
    rows.append(("data", writable, "writable" if writable else f"not writable: {config.DATA_DIR}"))
    rows.append(("warehouse", config.warehouse_path().exists(), str(config.warehouse_path())))
    blood = bool(config.BROWSER.get("blood_cdp_url") or os.environ.get("EFT_BLOOD_CDP_URL") or shutil.which("blood-browser"))
    rows.append(("blood-browser", blood, "configured" if blood else "not installed (Chromium fallback)"))
    return rows


def format_rows(rows: list[tuple[str, bool, str]]) -> str:
    return "\n".join(f"{'PASS' if ok else 'FAIL'}  {name:18} {detail}" for name, ok, detail in rows)
