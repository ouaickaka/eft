"""Cloudflare/deployment configuration: environment secrets and config TOML override file-based values."""

from __future__ import annotations

import base64
import gzip
import os
import subprocess
import sys
from pathlib import Path

from eft.utilities import config

ROOT = Path(__file__).resolve().parents[1]


def test_secret_reads_environment_before_the_local_secret_file(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SECRETS_DIR", tmp_path)
    monkeypatch.setenv("EFT_SECRET_OPENROUTER", "env-key\n")
    (tmp_path / "openrouter").write_text("file-key\n")
    assert config.read_secret("openrouter") == "env-key"


def test_config_toml_environment_overrides_the_config_file():
    base = (ROOT / "config.example.toml").read_text().replace('name = "Alex Example"', 'name = "Cloud Example"')
    env = {**os.environ, "EFT_CONFIG_TOML": base}
    result = subprocess.run(
        [sys.executable, "-c", "from eft.utilities import config; print(config.PROFILE_FIELDS['name'])"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "Cloud Example"


def test_compressed_config_toml_environment_is_supported():
    base = (ROOT / "config.example.toml").read_text().replace('name = "Alex Example"', 'name = "Gzip Example"')
    packed = base64.b64encode(gzip.compress(base.encode())).decode()
    env = {**os.environ, "EFT_CONFIG_TOML_GZ": packed}
    result = subprocess.run(
        [sys.executable, "-c", "from eft.utilities import config; print(config.PROFILE_FIELDS['name'])"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "Gzip Example"
