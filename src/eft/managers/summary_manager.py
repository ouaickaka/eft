"""Manager: write the small JSON snapshot the private web UI reads from R2."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, date, datetime

from eft.resource_access import application_access, job_store, report_access
from eft.utilities import config


def _store(store: job_store.JobStore | None) -> job_store.JobStore:
    return store if store is not None else job_store.JobStore()


def build_summary(store: job_store.JobStore | None = None) -> dict:
    db = _store(store)
    apps = db.applications_view()
    applied = [a for a in apps if a.applied_on]
    replies = db.load_replies(newest_first=True)
    today = date.today().isoformat()
    outcomes = Counter(a.outcome or "open" for a in applied)
    recent_apps = sorted(applied, key=lambda a: a.applied_on or "", reverse=True)[:12]
    last_run = None
    try:
        last_run = json.loads((config.DATA_DIR / "last_run.json").read_text())
    except Exception:
        pass
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "last_run": last_run,
        "applications_total": len(applied),
        "applications_today": sum(1 for a in applied if (a.applied_on or "")[:10] == today),
        # Sends the warehouse does not have. "sending" means nobody knows whether it went out: the owner checks.
        "check_sends": [
            {name: record[name] for name in ("job", "company", "title", "at", "state")}
            for record in application_access.send_records()
            if not db.job_is_applied(record["key"])
        ],
        "outcomes": dict(outcomes),
        "replies": dict(Counter(r.kind for r in replies)),
        "shortlist_total": len(db.screened_shortlist()),
        "recent_applications": [
            {
                "company": a.job.company,
                "title": a.job.title,
                "applied_on": a.applied_on,
                "outcome": a.outcome or "open",
                "location": a.job.location,
            }
            for a in recent_apps
        ],
        "recent_replies": [
            {
                "received": r.received[:10],
                "kind": r.kind,
                "sender": r.sender,
                "subject": r.subject[:160],
                "company": r.company,
                "role": r.role,
            }
            for r in replies[:12]
        ],
    }


def write_summary(*, store: job_store.JobStore | None = None) -> str:
    payload = build_summary(store)
    report_access.write_summary(payload)
    return str(config.DATA_DIR / "summary.json")
