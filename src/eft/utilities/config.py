"""Configuration, paths, the public profile template and secret lookup.

Secrets live outside the repository (or in Cloudflare secrets); personal values can be supplied through an untracked
`config.toml` or `EFT_CONFIG_FILE`. Never commit personal configuration.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import tomllib
from pathlib import Path

from eft.contracts import EftError

PACKAGE_DIR = Path(__file__).resolve().parents[1]  # src/eft
REPO_ROOT = Path(__file__).resolve().parents[3]  # repository root (src layout)
ASSETS_DIR = PACKAGE_DIR / "assets"
CV_CSS = ASSETS_DIR / "cv.css"


def _config_file() -> Path:
    requested = os.environ.get("EFT_CONFIG_FILE")
    if requested:
        return Path(requested).expanduser()
    local = REPO_ROOT / "config.toml"
    return local if local.exists() else REPO_ROOT / "config.example.toml"


def _path_from(value: str, default: str) -> Path:
    raw = value or default
    path = Path(raw).expanduser()
    return path if path.is_absolute() else REPO_ROOT / path


CONFIG_FILE = _config_file()
DATA_DIR = REPO_ROOT / "data"
CVS_DIR = DATA_DIR / "cvs"
ATTACHMENTS_DIR = DATA_DIR / "attachments"
LEGACY_DB_NAME = "jobs.db"  # pre-medallion database, read only by `eft migrate-legacy`
WAREHOUSE_DB_NAME = "warehouse.db"  # silver and gold tables
SECRETS_DIR = Path.home() / ".config" / "eft"
MCP_TOKEN_FILE_NAME = "mcp_token"
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024

with CONFIG_FILE.open("rb") as _fh:
    _RAW = tomllib.load(_fh)
if os.environ.get("EFT_CONFIG_TOML"):
    _RAW = tomllib.loads(os.environ["EFT_CONFIG_TOML"])
if os.environ.get("EFT_CONFIG_TOML_GZ"):
    _RAW = tomllib.loads(gzip.decompress(base64.b64decode(os.environ["EFT_CONFIG_TOML_GZ"])).decode())

# Optional live overrides written by the private MCP/dashboard (data/answer_overrides.json).
try:
    _overrides = json.loads((DATA_DIR / "answer_overrides.json").read_text())
    for _section in ("answers", "profile"):
        if isinstance(_overrides.get(_section), dict) and isinstance(_RAW.get(_section), dict):
            _RAW[_section].update(_overrides[_section])
except Exception:
    pass


_missing = [name for name in ("location", "screening", "cv") if name not in _RAW]
if _missing:
    raise EftError(f"config has no [{'], ['.join(_missing)}] table: copy them from config.example.toml and put your own values in")

SEARCH: dict = _RAW["search"]
LOCATION: dict = _RAW["location"]  # where you work from: used by searches, filtering and form answers
SCREENING: dict = _RAW["screening"]  # the screening questions that describe you
CV_RULES: dict = _RAW["cv"]  # what tailoring may change, and the terms that are true for you
COMPANY_SLUGS: list[str] = _RAW["companies"]["slugs"]
STORAGE: dict = _RAW["storage"]
APPLY: dict = _RAW["apply"]
MAIL: dict = {
    "send_feedback": False,
    "smtp_host": "smtp.mail.me.com",
    "smtp_port": 465,
    **_RAW.get("mail", {}),
}
AI: dict = {
    "provider": "auto",
    "opencode_decision_model": "jev-1.14",
    "opencode_writer_model": "deepseek-v4.1-flash",
    "opencode_extraction_model": "deepseek-v4.1-flash",
    **_RAW.get("ai", {}),
}
BROWSER: dict = {
    "backend": "auto",
    "blood_routes": ["workable", "lever"],
    "blood_page_memory_mb": 1536,
    "blood_port": 9222,
    "blood_cdp_url": "",
    "fallback_chromium": True,
    "block_heavy_assets": True,
    **_RAW.get("browser", {}),
}
# The hiring-without-whiteboards community list. No table, or enabled = false, changes nothing at all.
WHITEBOARDS: dict = {"enabled": False, "discover": False, "rank_points": 5, "boards_per_run": 25, **_RAW.get("whiteboards", {})}
ANSWERS: dict = _RAW["answers"]
PROFILE_FIELDS: dict = _RAW["profile"]  # contact details and CV path for the apply step
BASE_CV_PDF: Path = _path_from(PROFILE_FIELDS.get("cv_pdf", ""), "data/cv.pdf")
LINKEDIN_URL = "https://" + PROFILE_FIELDS["linkedin"]
CV_MARKDOWN = Path(os.environ.get("EFT_CV_MARKDOWN", _path_from(PROFILE_FIELDS.get("cv_markdown", ""), "data/base_cv.md")))
MANUAL_APPLICATION_LOG = _path_from(PROFILE_FIELDS.get("manual_application_log", ""), "data/job_applications.md")
_MAILBOX = _RAW.get("mailbox", {})
MAILBOX_HOST = _MAILBOX.get("host", "imap.mail.me.com")
MAILBOX_PORT = int(_MAILBOX.get("port", 993))
OWNER_EMAIL = PROFILE_FIELDS["email"]
OWNER_PHONE = PROFILE_FIELDS["phone"]
MAILBOX_USER = _MAILBOX.get("user", OWNER_EMAIL)
_EVIDENCE = _RAW.get("evidence", {})
PROFILE = str(_EVIDENCE.get("profile", "")).strip()
EVIDENCE = str(_EVIDENCE.get("evidence", PROFILE)).strip()
STOP_FILE_NAME = "STOP"  # data/STOP: while it exists, nothing is submitted


def bronze_dir() -> Path:
    """Raw layer: content-addressed gzip payloads and their manifest. Resolved at call time so tests can redirect it."""
    return DATA_DIR / "bronze"


def warehouse_path() -> Path:
    return DATA_DIR / WAREHOUSE_DB_NAME


def legacy_db_path() -> Path:
    return DATA_DIR / LEGACY_DB_NAME


def applications_dir() -> Path:
    """Apply step: one folder per job (run record, evidence, screenshots). Resolved at call time so tests can redirect it."""
    return DATA_DIR / "applications"


def stop_file() -> Path:
    """The kill switch: while this file exists, the apply step submits nothing."""
    return DATA_DIR / STOP_FILE_NAME


def mail_cursor_path() -> Path:
    """Last processed IMAP UID per mailbox, so replies only fetch new mail."""
    return DATA_DIR / "mail_cursor.json"


class MissingSecret(EftError):
    """A secret file under ~/.config/eft does not exist."""


def secret_path(name: str) -> Path:
    return SECRETS_DIR / name


def read_secret(name: str) -> str | None:
    """Secret from an environment variable when set (Cloudflare secrets), else from ~/.config/eft."""
    env_name = "EFT_SECRET_" + re.sub(r"[^A-Z0-9]+", "_", name.upper())
    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip():
        return env_value.strip()
    path = secret_path(name)
    return path.read_text().strip() if path.exists() else None


def require_secret(name: str) -> str:
    value = read_secret(name)
    if value is None:
        raise MissingSecret(f"missing secret: create ~/.config/eft/{name}")
    return value
