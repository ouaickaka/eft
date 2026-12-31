"""ResourceAccess: the apply step's route adapters and its files. Nothing here imports a browser.

A route is one way to reach an application form (an employer's ATS page, a job board's form). Each route is an object that
follows RouteAdapter below. select_route() returns the route for an advert, or None: the advert is then applied to by hand
(status 'manual'). Browser-driven routes belong in resource_access/applications/, the only package allowed to import
playwright. The routes are registered by resource_access/applications/ when the apply manager is imported.

Files, one folder per job: data/applications/<source>-<ext_id>/
  run.json         the latest run (questions, answers with their sources, status, fingerprint). bronze keeps every run.
  submitting.json  the send record: written before the submit click with state "sending", rewritten as "sent" once the
                   result is known, removed only when the site clearly did not take the form. While it exists the job is
                   never submitted again. "sending" left behind means nobody knows whether it went out: the owner checks.
  evidence.json    what the route returned after a submit
  *.png            screenshots
The kill switch is data/STOP: while it exists nothing is submitted.

A container's disk dies with it, so when EFT_STATE_REMOTE names the stored copy of data/ (cloudflare/run.sh sets it) the
send record is copied there with rclone as it changes, not only by the sync at the end of the run.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any, Protocol

from eft.contracts import Answer, EftError, FormQuestion, SendStoreError, StoredJob
from eft.resource_access import raw_store
from eft.utilities import config

log = logging.getLogger(__name__)
REMOTE_ENV = "EFT_STATE_REMOTE"
# Never logged, even when rclone repeats one in an error.
SECRET_ENV = ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ACCOUNT_ID")
APPLICATION_KIND = "application"  # bronze kind: one payload per run record
RUN_FILE = "run.json"
SUBMITTING_FILE = "submitting.json"
EVIDENCE_FILE = "evidence.json"


class RouteAdapter(Protocol):
    """What the apply manager needs from one route, called in this order: open, read_questions, fill, screenshot,
    submit (only after the manager approves it), close. close always runs, even after an error.

    Optional attributes: `apply_types` (a tuple of apply_type values this route accepts; empty or missing means any) and
    `login()` (the step behind `eft apply --login ROUTE`).
    """

    name: str

    def detect(self, url: str) -> bool: ...
    def open(self, job: StoredJob) -> None: ...
    def read_questions(self) -> list[FormQuestion]: ...
    def fill(self, answers: list[Answer], cv_path: Path | None) -> list[FormQuestion]: ...  # the questions it could not fill
    def screenshot(self, path: Path) -> None: ...
    def submit_button_found(self) -> bool: ...
    def submit(self) -> dict[str, Any]: ...
    def close(self) -> None: ...


# The registry. Tests replace this list; select_route reads it at call time.
ROUTES: list[RouteAdapter] = []


def register(adapter: RouteAdapter) -> None:
    ROUTES.append(adapter)


def routes() -> list[RouteAdapter]:
    return list(ROUTES)


def route_named(name: str) -> RouteAdapter:
    for route in ROUTES:
        if route.name == name:
            return route
    known = ", ".join(route.name for route in ROUTES) or "none"
    raise EftError(f"no route named {name!r}; registered routes: {known}")


def select_route(url: str | None, apply_type: str | None) -> RouteAdapter | None:
    """The first registered route that accepts this advert, or None (apply by hand).

    A route accepts an advert when its detect(url) is true and, if it names apply_types, the advert's apply_type is one of them.
    """
    if not url:
        return None
    for route in ROUTES:
        accepted = getattr(route, "apply_types", ())
        if accepted and apply_type not in accepted:
            continue
        if route.detect(url):
            return route
    return None


# --- per-job files ---------------------------------------------------------------------------------


def folder_name(job_key: tuple[str, str]) -> str:
    """A file-system-safe name for one job: source and ext_id, anything else replaced."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", f"{job_key[0]}-{job_key[1]}")


def _folder(job_key: tuple[str, str]) -> Path:
    return config.applications_dir() / folder_name(job_key)


def folder_for(job_key: tuple[str, str]) -> Path:
    folder = _folder(job_key)
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def screenshot_path(job_key: tuple[str, str], name: str) -> Path:
    return folder_for(job_key) / name


def write_run(job_key: tuple[str, str], record: dict[str, Any], *, source: str) -> Path:
    """Save the latest run for this job and keep every run in bronze. `source` is the route name (or 'manual')."""
    folder = folder_for(job_key)
    path = folder / RUN_FILE
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str) + "\n")
    raw_store.record(
        APPLICATION_KIND,
        source,
        raw_store.canonical_json(record),
        ext="json",
        query={"job": folder_name(job_key), "mode": record["mode"], "at": record["at"]},
    )
    return path


def read_run(job_key: tuple[str, str]) -> dict[str, Any] | None:
    path = _folder(job_key) / RUN_FILE
    return json.loads(path.read_text()) if path.exists() else None


def _remote(command: str, path: Path) -> None:
    """Copy one file under data/ to the stored copy of data/, or delete it there. Nothing to do without one (a local run)."""
    base = os.environ.get(REMOTE_ENV)
    if not base:
        return
    target = f"{base}/{path.relative_to(config.DATA_DIR).as_posix()}"
    args = ["copyto", str(path), target] if command == "save" else ["deletefile", target]
    try:
        subprocess.run(["rclone", *args], check=True, capture_output=True, timeout=120)
    except subprocess.SubprocessError as exc:
        log.warning("rclone %s failed: %s", args[0], _last_lines(exc.stderr))
        raise


def _last_lines(output: bytes | None) -> str:
    """The end of what rclone said, without the storage account or keys."""
    text = (output or b"").decode(errors="replace")
    for name in SECRET_ENV:
        if os.environ.get(name):
            text = text.replace(os.environ[name], f"[{name}]")
    return " | ".join(line[:300] for line in text.strip().splitlines()[-3:]) or "(no message)"


def check_send_records_can_be_stored() -> None:
    """Write a small record to the stored copy and delete it again. Raises when either fails: then nothing can be sent.
    The name is new each time, because overwriting a file that exists can work where writing a new one does not."""
    if not os.environ.get(REMOTE_ENV):
        return
    path = config.DATA_DIR / f"send-check-{uuid.uuid4().hex}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    step = "written"
    try:
        _remote("save", path)
        step = "deleted"
        _remote("remove", path)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SendStoreError(
            f"nothing applied: a send record could not be {step} in storage ({type(exc).__name__}); see the rclone message above"
        ) from exc
    finally:
        path.unlink(missing_ok=True)


def _put_send_record(job_key: tuple[str, str], record: dict[str, Any]) -> Path:
    path = folder_for(job_key) / SUBMITTING_FILE
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=str) + "\n")
    return path


def write_submitting(job_key: tuple[str, str], record: dict[str, Any]) -> None:
    """Save the intention to send, durably. Raises when it cannot be stored: then the caller must not send."""
    path = _put_send_record(job_key, {**record, "state": "sending"})
    try:
        _remote("save", path)
    except (OSError, subprocess.SubprocessError) as exc:
        clear_submitting(job_key)
        raise EftError(f"not sent: the record of the send could not be stored first ({type(exc).__name__})") from exc


def mark_sent(job_key: tuple[str, str], record: dict[str, Any]) -> None:
    """The application went out. A failed copy is only logged: the stored record stays "sending", so it is not resent."""
    path = _put_send_record(job_key, {**record, "state": "sent"})
    try:
        _remote("save", path)
    except (OSError, subprocess.SubprocessError) as exc:
        log.error("sent, but the stored record still says sending: %s", type(exc).__name__)


def submission_in_progress(job_key: tuple[str, str]) -> bool:
    return (_folder(job_key) / SUBMITTING_FILE).exists()


def clear_submitting(job_key: tuple[str, str]) -> None:
    """The site did not take the form, so the job may be tried again."""
    path = _folder(job_key) / SUBMITTING_FILE
    path.unlink(missing_ok=True)
    try:
        _remote("remove", path)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("could not remove the stored send record: %s", type(exc).__name__)


def send_records() -> list[dict[str, Any]]:
    """Every send record, with "key" (source, ext_id) added. One that cannot be read counts as "sending"."""
    records = []
    for path in sorted(config.applications_dir().glob(f"*/{SUBMITTING_FILE}")):
        try:
            found = json.loads(path.read_text())
        except (OSError, ValueError):
            found = {}
        blank = {"job": path.parent.name, "company": "", "title": "", "apply_type": "", "route": "", "at": "", "state": "sending"}
        record = {**blank, **(found if isinstance(found, dict) else {})}
        source, _, ext_id = str(record["job"]).partition(":")
        records.append({**record, "key": (source, ext_id)})
    return records


def write_evidence(job_key: tuple[str, str], evidence: dict[str, Any]) -> Path:
    path = folder_for(job_key) / EVIDENCE_FILE
    path.write_text(json.dumps(evidence, indent=2, ensure_ascii=False, default=str) + "\n")
    return path


def kill_switch_engaged() -> bool:
    return config.stop_file().exists()
