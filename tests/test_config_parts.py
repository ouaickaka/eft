"""A config too big for one Cloudflare secret goes up in parts. The upload script is run for real against a fake wrangler,
and what it sends is read back by the config the container imports."""

from __future__ import annotations

import base64
import gzip
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
# Without its comments the example fits in one part.
EXAMPLE = "\n".join(line for line in (ROOT / "config.example.toml").read_text().splitlines() if not line.startswith("#"))
PREFIX = "EFT_CONFIG_TOML_GZ_"
posix = pytest.mark.skipif(os.name == "nt", reason="the upload script and the fake npx need a POSIX shell")


def named(name: str, filler: int = 0) -> str:
    """The example config under another name; `filler` characters that do not compress make it need more parts."""
    noise = random.Random(filler).randbytes(filler // 2).hex()
    return EXAMPLE.replace('name = "Alex Example"', f'name = "{name}"') + f"\n# {noise}\n"


def upload(tmp_path: Path, config: str, *args: str, listed: tuple[str, ...] = (), fail: str = ""):
    """scripts/cloudflare-bootstrap.sh in a copy of the repo. Returns (process, wrangler calls, JSON sent)."""
    app = tmp_path / "app"
    (app / "scripts").mkdir(parents=True, exist_ok=True)
    shutil.copy(ROOT / "scripts" / "cloudflare-bootstrap.sh", app / "scripts")
    (app / "config.toml").write_text(config)
    names = json.dumps([{"name": name, "type": "secret_text"} for name in listed])
    npx = tmp_path / "npx"
    npx.write_text(f"""#!/bin/sh
echo "$@" >> "{tmp_path}/calls"
case "$*" in *"$FAIL"*) [ -z "$FAIL" ] || {{ echo refused >&2; exit 1; }} ;; esac
case "$*" in
  *"secret list"*) echo '{names}' ;;
  *"secret bulk"*) cat > "{tmp_path}/sent" ;;
  *"secret put"*) cat >/dev/null ;;
esac
""")
    npx.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp_path), "FAIL": fail}
    done = subprocess.run(["/bin/sh", str(app / "scripts" / "cloudflare-bootstrap.sh"), *args], env=env, capture_output=True, text=True)
    calls, sent = tmp_path / "calls", tmp_path / "sent"
    return done, calls.read_text() if calls.exists() else "", json.loads(sent.read_text()) if sent.exists() else None


def load(env: dict[str, str]):
    """Import the config as the container does, with only these config variables."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("EFT_CONFIG_TOML")}
    code = "from eft.utilities import config; print(config.PROFILE_FIELDS['name'], config.CONFIG_SOURCE, sep='|')"
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=clean | env, capture_output=True, text=True)


def parts_of(tmp_path: Path, config: str) -> dict[str, str]:
    done, _, sent = upload(tmp_path, config, "--config-only")
    assert done.returncode == 0, done.stderr
    return sent


def older(name: str) -> dict[str, str]:
    packed = base64.b64encode(gzip.compress(named(name).encode())).decode()
    return {"EFT_CONFIG_TOML": named(name), "EFT_CONFIG_TOML_GZ": packed}


@posix
@pytest.mark.parametrize(("filler", "count"), [(0, 1), (8_000, 3)])
def test_uploaded_parts_read_back_as_the_config(tmp_path, filler, count):
    parts = parts_of(tmp_path, named("Parts Example", filler))
    assert sorted(parts) == [f"{PREFIX}{n}" for n in range(1, count + 1)]
    assert max(map(len, parts.values())) < 4100
    assert load(parts).stdout.strip() == f"Parts Example|{PREFIX}1..{count}"


@posix
def test_parts_win_over_the_older_names(tmp_path):
    parts = parts_of(tmp_path, named("Parts Example"))
    assert load(older("Old Example") | parts).stdout.startswith("Parts Example|")


@posix
@pytest.mark.parametrize("broken", ["first missing", "middle missing", "last missing", "stale extra", "cut off", "mixed"])
def test_a_set_that_does_not_add_up_stops_without_showing_the_config(tmp_path, broken):
    parts = parts_of(tmp_path, named("Secret Example", 8_000))
    other = parts_of(tmp_path, named("Other Example", 14_000))
    if broken.endswith("missing"):
        del parts[PREFIX + {"first": "1", "middle": "2", "last": "3"}[broken.split()[0]]]
    elif broken == "stale extra":
        parts[f"{PREFIX}4"] = other[f"{PREFIX}4"]
    elif broken == "cut off":
        parts[f"{PREFIX}2"] = parts[f"{PREFIX}2"][:-8]
    else:
        parts[f"{PREFIX}2"] = other[f"{PREFIX}2"]
    done = load(older("Old Example") | parts)
    assert done.returncode != 0 and done.stdout == ""
    assert "incomplete, cut off or left over" in done.stderr
    assert "Example" not in done.stderr and all(value[-40:] not in done.stderr for value in parts.values())


@posix
def test_the_upload_removes_parts_no_longer_used_and_touches_no_other_secret(tmp_path):
    listed = (f"{PREFIX}1", f"{PREFIX}2", f"{PREFIX}3", "EFT_CONFIG_TOML_GZ", "EFT_SECRET_ICLOUD")
    done, calls, sent = upload(tmp_path, named("Parts Example"), "--config-only", listed=listed)
    assert done.returncode == 0, done.stderr
    assert sent[f"{PREFIX}2"] is None and sent[f"{PREFIX}3"] is None
    assert sorted(sent) == [f"{PREFIX}1", f"{PREFIX}2", f"{PREFIX}3"]
    assert "secret put" not in calls and "r2" not in calls
    assert sent[f"{PREFIX}1"] not in calls + done.stdout + done.stderr


@posix
def test_doctor_names_where_the_config_came_from(tmp_path):
    clean = {key: value for key, value in os.environ.items() if not key.startswith("EFT_CONFIG_TOML")}
    code = "from eft.utilities import doctor; print(doctor.checks()[0])"
    parts = parts_of(tmp_path, named("Parts Example"))
    for env, source in ((parts, f"{PREFIX}1..1"), (older("Old Example"), "EFT_CONFIG_TOML_GZ"), ({}, "toml")):
        done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=clean | env, capture_output=True, text=True, check=True)
        assert done.stdout.startswith("('config', True, ") and done.stdout.strip().endswith(f"{source}')")


@posix
def test_dry_run_shows_sizes_and_calls_nothing(tmp_path):
    done, calls, sent = upload(tmp_path, named("Parts Example", 8_000), "--dry-run")
    assert done.returncode == 0 and "3 part(s) of 4" in done.stderr
    assert calls == "" and sent is None and done.stdout == ""


@posix
@pytest.mark.parametrize("fail", ["secret list", "secret bulk", "secret put"])
def test_a_failed_upload_fails_the_script(tmp_path, fail):
    key = tmp_path / ".config" / "eft"
    key.mkdir(parents=True)
    (key / "icloud").write_text("invented")
    done, _, _ = upload(tmp_path, named("Parts Example"), fail=fail)
    assert done.returncode != 0 and "Secrets uploaded" not in done.stdout


@posix
def test_the_local_wrangler_file_is_used_and_a_missing_secret_file_is_skipped(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "wrangler.local.jsonc").write_text("{}")
    done, calls, _ = upload(tmp_path, named("Parts Example"))
    assert done.returncode == 0, done.stderr
    assert all(line.endswith("--config wrangler.local.jsonc") for line in calls.splitlines())
