"""A run can die at any moment, and its disk with it. These tests kill one around the submit click, give the next one only
what had reached R2, and check that nothing is lost or sent twice. cloudflare/run.sh is run for real against a fake rclone."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from eft.clients import cli
from eft.contracts import EftError, SendStoreError
from eft.engines import selection_engine
from eft.managers import apply_manager, summary_manager
from eft.resource_access import application_access, job_store
from eft.utilities import config
from tests.apply_support import CLOCK, FORM, FakeModel, add_job, routes
from tests.fakes import FakeRoute

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == "nt", reason="run.sh and the fake rclone need a POSIX shell")


class Killed(BaseException):
    """The container stopping: nothing in eft catches it."""


@pytest.fixture
def r2(tmp_path, monkeypatch):
    """A fake R2 with rclone on PATH; returns the folder standing for the bucket."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "rclone").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{ROOT / "tests" / "fake_rclone.py"}" "$@"\n')
    (tools / "rclone").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_R2", str(tmp_path / "r2"))
    monkeypatch.setenv(application_access.REMOTE_ENV, "r2:bucket/data")
    return tmp_path / "r2" / "bucket"


class Route(FakeRoute):
    """Counts what reached the employer across containers, and can die before or after the click."""

    def __init__(self, die: str | None = None):
        super().__init__(questions=FORM)
        self.die = die

    def submit(self):
        if self.die == "before":
            raise Killed
        result = super().submit()
        if self.die == "after":
            raise Killed
        return result


def stored_state(r2: Path, *ids: str) -> None:
    """A warehouse with these jobs, as the sync at the end of an earlier run left it in R2."""
    with job_store.JobStore(config.warehouse_path()) as db:
        for ext_id in ids:
            add_job(db, ext_id)
    shutil.copytree(config.DATA_DIR, r2 / "data", dirs_exist_ok=True)


def new_container(r2: Path) -> None:
    shutil.rmtree(config.DATA_DIR)
    shutil.copytree(r2 / "data", config.DATA_DIR)


def apply(monkeypatch, route: Route, **options):
    routes(monkeypatch, route)
    with job_store.JobStore(config.warehouse_path()) as db:
        options.setdefault("sleep", lambda _seconds: None)
        return apply_manager.auto(store=db, decisions=FakeModel(), clock=CLOCK, jitter=lambda: 0.0, **options)


def check_sends() -> list[dict]:
    with job_store.JobStore(config.warehouse_path()) as db:
        return summary_manager.build_summary(db)["check_sends"]


def test_killed_before_the_send_record_is_stored_the_job_is_sent_once_by_the_next_run(r2, monkeypatch):
    stored_state(r2, "1")

    def die(*_args):
        raise Killed

    first = Route()
    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(application_access, "write_submitting", die)
        apply(monkeypatch, first)
    new_container(r2)
    second = Route()
    apply(monkeypatch, second)

    assert (first.submitted, second.submitted) == (0, 1)


@pytest.mark.parametrize(("moment", "sent"), [("before", 0), ("after", 1)])
def test_killed_between_the_record_and_the_result_the_job_is_flagged_and_never_resent(r2, monkeypatch, moment, sent):
    stored_state(r2, "1")
    first = Route(die=moment)
    with pytest.raises(Killed):
        apply(monkeypatch, first)
    new_container(r2)
    second = Route()

    assert apply(monkeypatch, second) == []
    assert (first.submitted, second.submitted) == (sent, 0)
    assert [(c["job"], c["state"]) for c in check_sends()] == [("reed:1", "sending")]


def test_killed_after_the_result_the_next_run_puts_the_application_back(r2, monkeypatch):
    stored_state(r2, "1", "2")

    def die(_seconds):
        raise Killed  # the pause before the second application: the first is sent, the warehouse never stored

    first = Route()
    with pytest.raises(Killed):
        apply(monkeypatch, first, sleep=die)
    new_container(r2)
    assert [c["state"] for c in check_sends()] == ["sent"]
    second = Route()
    apply(monkeypatch, second)

    assert (first.submitted, second.submitted) == (1, 1)  # one each: the two jobs, once each
    with job_store.JobStore(config.warehouse_path()) as db:
        assert len(db.applications_applied_on("2026-05-10")) == 2
    assert check_sends() == []


def test_a_send_the_warehouse_lost_still_counts_toward_the_daily_cap(r2, monkeypatch):
    stored_state(r2, "1", "2")
    monkeypatch.setattr(selection_engine, "DAILY_TOTAL", 1)
    with pytest.raises(Killed):
        apply(monkeypatch, Route(die="after"))
    new_container(r2)
    second = Route()
    apply(monkeypatch, second)

    assert second.submitted == 0


def test_the_same_role_found_again_under_another_id_is_not_sent(r2, monkeypatch):
    stored_state(r2, "2")
    record = {"job": "lost:9", "company": "Company 2", "title": "Lead AI Engineer", "state": "sent", "at": "2026-05-09"}
    path = r2 / "data" / "applications" / "added-by-hand" / "submitting.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(record))
    new_container(r2)
    route = Route()

    assert apply(monkeypatch, route) == []
    with pytest.raises(EftError, match="not sent again"), job_store.JobStore(config.warehouse_path()) as db:
        apply_manager.check_submit_allowed(("reed", "2"), store=db, clock=CLOCK)


def test_nothing_is_sent_when_the_record_cannot_be_stored_first(r2, monkeypatch):
    stored_state(r2, "1")
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "submitting.json")  # the check before the first form still passes
    route = Route()

    (run,) = apply(monkeypatch, route)

    assert route.submitted == 0 and run.status == "failed" and "not sent" in run.error
    assert application_access.send_records() == []


def test_a_form_the_site_did_not_take_leaves_no_record_anywhere(r2, monkeypatch):
    stored_state(r2, "1")
    routes(monkeypatch, FakeRoute(questions=FORM, evidence={"form_still_open": True}))
    with job_store.JobStore(config.warehouse_path()) as db:
        apply_manager.auto(store=db, decisions=FakeModel(), clock=CLOCK)

    assert application_access.send_records() == []
    assert not list((r2 / "data").rglob("submitting.json"))


@pytest.mark.parametrize(("fail", "step"), [("copyto", "written"), ("deletefile", "deleted")])
def test_no_form_is_opened_when_a_record_cannot_be_written_and_deleted(r2, monkeypatch, fail, step):
    stored_state(r2, "1")
    monkeypatch.setenv("FAKE_RCLONE_FAIL", fail)
    route = Route()
    monkeypatch.setattr(route, "open", lambda _job: pytest.fail("a form was opened"))

    with pytest.raises(SendStoreError, match=f"could not be {step}"):
        apply(monkeypatch, route)

    assert route.submitted == 0 and not list(config.DATA_DIR.glob("send-check-*"))


def test_the_check_leaves_nothing_behind_and_writes_a_new_file_each_time(r2, monkeypatch):
    stored_state(r2, "1")

    def names() -> list[str]:
        return sorted(p.relative_to(r2).as_posix() for p in r2.rglob("*") if p.is_file())

    before = names()

    application_access.check_send_records_can_be_stored()
    application_access.check_send_records_can_be_stored()

    assert names() == before and not list(config.DATA_DIR.glob("send-check-*"))
    calls = Path(os.environ["FAKE_R2"] + ".log").read_text().splitlines()
    assert [c.split()[0] for c in calls] == ["copyto", "deletefile"] * 2
    assert calls[0] != calls[2]


def test_apply_auto_exits_6_and_logs_what_rclone_said_without_the_keys(r2, monkeypatch, caplog):
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "copyto")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "very-secret-key")

    with caplog.at_level(logging.WARNING):
        assert cli.main(["apply", "--auto"]) == 6

    assert "status code: 403" in caplog.text and "[R2_SECRET_ACCESS_KEY]" in caplog.text
    assert "very-secret-key" not in caplog.text


# --- cloudflare/run.sh ------------------------------------------------------------------------------------


def run_sh(tmp_path: Path, r2: Path, mode: str = "all", *, fail: str = "", secrets: bool = True, exits: str = ""):
    """run.sh in an empty container, with an eft that only notes what it was asked to do. `exits` is shell to end it with."""
    app = tmp_path / "app"
    shutil.rmtree(app, ignore_errors=True)
    app.mkdir()
    eft = tmp_path / "tools" / "eft"
    eft.write_text(f'#!/bin/sh\necho "$@" >> "{tmp_path / "eft.log"}"\n{exits}\n')
    eft.chmod(0o755)
    env = {**os.environ, "EFT_APP_DIR": str(app), "EFT_RUN_MODE": mode, "FAKE_RCLONE_FAIL": fail}
    env.pop("EFT_PROFILE_KEY", None)
    if secrets:
        env |= {"R2_BUCKET": "bucket", "R2_ACCOUNT_ID": "a", "R2_ACCESS_KEY_ID": "k", "R2_SECRET_ACCESS_KEY": "s"}
    else:
        env.pop("R2_BUCKET", None)
    result = subprocess.run(["/bin/sh", str(ROOT / "cloudflare" / "run.sh")], env=env, capture_output=True, text=True)
    log = tmp_path / "eft.log"
    ran = log.read_text().splitlines() if log.exists() else []
    log.unlink(missing_ok=True)
    return result.returncode, ran


def bucket(r2: Path) -> dict[str, str]:
    return {p.relative_to(r2).as_posix(): p.read_text() for p in sorted(r2.rglob("*")) if p.is_file()}


def put(r2: Path, name: str, text: str) -> None:
    (r2 / name).parent.mkdir(parents=True, exist_ok=True)
    (r2 / name).write_text(text)


@pytest.fixture
def stored(r2):
    put(r2, "data/warehouse.db", "the applications")
    put(r2, "data/applications/reed-1/submitting.json", "{}")
    put(r2, "control/commands/c1.json", "{}")
    put(r2, "control/answer_overrides.json", "{}")
    return r2


def test_a_good_run_applies_and_keeps_the_state(tmp_path, stored):
    status, ran = run_sh(tmp_path, stored)

    assert status == 0
    assert ran == ["daily", "apply --auto --max 8", "actions", "summary"]
    assert "data/warehouse.db" in bucket(stored) and "control/commands/c1.json" not in bucket(stored)


@pytest.mark.parametrize(
    "fail",
    [
        "sync r2:bucket/data data",
        "lsf r2:bucket/control",
        "copyto r2:bucket/control/answer_overrides.json",
        "sync r2:bucket/control/commands",
    ],
)
def test_a_failed_restore_runs_nothing_and_leaves_r2_alone(tmp_path, stored, fail):
    before = bucket(stored)

    status, ran = run_sh(tmp_path, stored, fail=fail)

    assert (status, ran) == (3, [])
    assert bucket(stored) == before


def test_applications_without_their_warehouse_stop_the_run(tmp_path, stored):
    (stored / "data" / "warehouse.db").unlink()

    assert run_sh(tmp_path, stored) == (3, [])


def test_a_state_that_cannot_be_stored_at_the_end_is_its_own_exit_code(tmp_path, stored):
    status, _ran = run_sh(tmp_path, stored, fail="sync data r2:bucket/data")

    assert status == 4


@pytest.mark.parametrize(
    ("exits", "expected"),
    [
        ('[ "$1" != apply ] || exit 6', 6),
        ('[ "$1" != apply ] || exit 6; exit 1', 6),  # later steps failing do not hide why nothing was sent
        ('[ "$1" != actions ] || exit 1', 1),
    ],
)
def test_the_exit_code_says_why_nothing_was_sent(tmp_path, stored, exits, expected):
    status, ran = run_sh(tmp_path, stored, exits=exits)

    assert status == expected and len(ran) == 4


def test_rclone_is_told_not_to_create_the_bucket(tmp_path, stored):
    """The R2 key may only touch objects, and the image's rclone creates the bucket before a single new file."""
    seen = tmp_path / "seen"

    run_sh(tmp_path, stored, exits=f'echo "$RCLONE_CONFIG_R2_NO_CHECK_BUCKET" > "{seen}"')

    assert seen.read_text() == "true\n"


def test_without_the_r2_secrets_nothing_runs(tmp_path, stored):
    assert run_sh(tmp_path, stored, secrets=False) == (3, [])


def test_a_config_that_cannot_be_read_runs_nothing_and_keeps_the_queued_actions(tmp_path, stored, monkeypatch):
    monkeypatch.setenv("EFT_CONFIG_TOML_GZ_2", "2:0:half")  # the first part is missing
    before = bucket(stored)

    assert run_sh(tmp_path, stored) == (5, [])
    assert bucket(stored) == before


@pytest.mark.parametrize("parts", [False, True])
def test_an_older_config_is_written_to_disk_only_when_there_are_no_parts(tmp_path, stored, monkeypatch, parts):
    older = (ROOT / "config.example.toml").read_text()
    monkeypatch.setenv("EFT_CONFIG_TOML", older)
    if parts:
        packed = base64.b64encode(gzip.compress(older.encode())).decode()
        monkeypatch.setenv("EFT_CONFIG_TOML_GZ_1", f"1:{hashlib.sha256(packed.encode()).hexdigest()[:16]}:{packed}")

    assert run_sh(tmp_path, stored)[0] == 0
    assert (tmp_path / "app" / "config.toml").exists() is not parts


def test_a_new_empty_bucket_still_runs(tmp_path, r2):
    status, ran = run_sh(tmp_path, r2, mode="daily")

    assert status == 0 and ran[0] == "daily"


def test_the_kill_switch_reaches_the_run(tmp_path, stored):
    put(stored, "control/STOP", "")

    run_sh(tmp_path, stored)

    assert (tmp_path / "app" / "data" / "STOP").exists()
