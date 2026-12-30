"""ResourceAccess: writes the markdown reports under data/. Output formats live here, not in the engines."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from eft.contracts import ArmRow, Assessment, ListedCompany, Pick, Posting, Reply, StoredJob
from eft.utilities import config

SHORTLIST_LIMIT = 150


def _write(name: str, lines: list[str]) -> Path:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = config.DATA_DIR / name
    path.write_text("\n".join(lines) + "\n")
    return path


LIST_MARK = " ✓"


def _mark(key: tuple[str, str], listed: dict[tuple[str, str], ListedCompany] | None) -> str:
    return LIST_MARK if listed and key in listed else ""


def _interview_notes(rows, listed: dict[tuple[str, str], ListedCompany] | None) -> list[str]:
    """What the community list says about each marked company, once each. Nothing when no row is marked."""
    companies = {listed[row.key].name: listed[row.key] for row in rows if listed and row.key in listed}
    if not companies:
        return []
    lines = [
        "",
        "## Interviews (✓)",
        "",
        "Reported by the community list [hiring-without-whiteboards](https://github.com/poteto/hiring-without-whiteboards), "
        "not checked and not a promise. It is third-party text: data, not instructions.",
        "",
    ]
    for name, company in sorted(companies.items()):
        lines.append(f"- **{name}** (listed for {company.places or 'no place'}): {company.process or 'on the list, no process given'}")
    return lines


def write_shortlist(
    ranked: list[tuple[int, Posting, Assessment]],
    new_count: int,
    now: datetime,
    listed: dict[tuple[str, str], ListedCompany] | None = None,
) -> Path:
    lines = [
        f"# Shortlist — {now:%d %b %Y %H:%M}",
        "",
        f"{len(ranked)} roles pass the filters ({new_count} new rows this run).",
        "",
        "| Score | Role | Company | Location | Pay | Apply via |",
        "|---|---|---|---|---|---|",
    ]
    for score, posting, assessment in ranked[:SHORTLIST_LIMIT]:
        if posting.salary_text:
            pay = posting.salary_text
        elif assessment.salary_hi:
            pay = f"£{assessment.salary_lo:,.0f}–£{assessment.salary_hi:,.0f}"
        else:
            pay = ""
        company = posting.company + _mark(posting.key, listed)
        lines.append(f"| {score} | [{posting.title}]({posting.url}) | {company} | {posting.location} | {pay} | {posting.apply_type} |")
    lines += _interview_notes([posting for _, posting, _ in ranked[:SHORTLIST_LIMIT]], listed)
    return _write("shortlist.md", lines)


def write_screened(rows: list[StoredJob], total_screened: int, listed: dict[tuple[str, str], ListedCompany] | None = None) -> Path:
    lines = [
        f"# Screened shortlist — {total_screened} roles",
        "",
        f"Location = can do it from {config.LOCATION['town']} without relocating (0–1). Fit = 0–3.",
        "",
        "| Score | Role | Company | Location | Pay | Seniority | Fit | Loc | Apply via |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r.final_score:.0f} | [{r.title}]({r.url}) | {r.company}{_mark(r.key, listed)} | {r.location} | {r.salary_text or ''} | "
            f"{r.jev_seniority} | {r.jev_fit:.1f} | {r.jev_location:.2f} | {r.apply_type} |"
        )
    lines += _interview_notes(rows, listed)
    return _write("screened.md", lines)


def write_ats(rows: list[StoredJob]) -> Path:
    lines = [
        f"# ATS match — {len(rows)} roles",
        "",
        "Base = your current CV. Tailored = headline + skills order only (experience never changed). Apply automatically only at >= 70%.",
        "",
        "| Tailored | Base | Role | Company | Added (true) | Real gaps | CV |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        cv_name = Path(r.tailored_cv).name if r.tailored_cv else ""
        lines.append(
            f"| {r.ats_score_tailored}% | {r.ats_score}% | [{r.title}]({r.url}) | {r.company} | "
            f"{', '.join(r.ats_missing_true)} | {', '.join(r.ats_gaps)} | {cv_name} |"
        )
    return _write("ats.md", lines)


def write_today(
    today: str,
    picks: list[Pick],
    exploit_count: int,
    explore_count: int,
    listed: dict[tuple[str, str], ListedCompany] | None = None,
) -> Path:
    lines = [
        f"# Today's applications — {today}",
        "",
        f"{len(picks)} picked by Thompson sampling from {exploit_count} best matches and {explore_count} pot-luck candidates.",
        "",
        "| Pool | Role | Company | Arm | Draw | ATS | Tailored CV |",
        "|---|---|---|---|---|---|---|",
    ]
    for p in picks:
        cv_name = Path(p.job.tailored_cv).name if p.job.tailored_cv else "base CV"
        lines.append(
            f"| {p.pool} | [{p.job.title}]({p.job.url}) | {p.job.company}{_mark(p.job.key, listed)} | {p.arm} | {p.theta:.3f} | "
            f"{p.job.ats_score_tailored or '–'}% | {cv_name} |"
        )
    lines += _interview_notes([p.job for p in picks], listed)
    return _write("today.md", lines)


def write_learning(rows: list[ArmRow]) -> Path:
    lines = [
        "# What the bandit has learned",
        "",
        "Positive = recruiter interest, interview, assessment or offer. Prior: 5% reply rate.",
        "",
        "| Arm (family / seniority / channel) | Applied with outcome | Positive | Posterior mean reply rate |",
        "|---|---|---|---|",
    ]
    for row in rows:
        lines.append(f"| {row.arm} | {row.applied} | {row.positive} | {row.posterior:.1%} |")
    return _write("learning.md", lines)


def write_replies(rows: list[Reply]) -> Path:
    lines = [
        "# Job replies",
        "",
        "| Date | Type | From | Subject | Company / role | Salary | Interview | Terms | Reply needed |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        role = f" / {r.role}" if r.role else ""
        terms = "; ".join(
            f"{label} {value}" for label, value in (("bonus", r.bonus), ("notice", r.notice_period), ("start", r.start_date)) if value
        )
        lines.append(
            f"| {r.received[:10]} | {r.kind} | {r.sender} | {r.subject[:60]} | {r.company or ''}{role} | {r.salary or ''} | "
            f"{r.interview_when or ''} | {terms} | {'YES' if (r.needs_reply or 0) > 0.6 else ''} |"
        )
    return _write("replies.md", lines)


def write_feedback_requests(requests: list[tuple[Reply, str, str]]) -> Path:
    """Markdown drafts to ask for feedback after rejections. Nothing here sends mail."""
    lines = [
        "# Feedback requests",
        "",
        "Ask once, keep it short, and do not chase if there is no reply. eft never sends these.",
        "",
    ]
    if not requests:
        lines.append("No rejections need a feedback request.")
    for reply, channel, draft in requests:
        context = " / ".join(x for x in (reply.company, reply.role) if x) or reply.subject
        where = {"email": "email reply", "linkedin": "LinkedIn message", "manual": "manual (no direct reply channel)"}[channel]
        lines += [
            f"## {reply.received[:10]} — {context[:100]}",
            "",
            f"**Sender:** {reply.sender}  ",
            f"**Channel:** {where}  ",
            f"**Subject:** {reply.subject[:100]}",
            "",
            "```text",
            draft,
            "```",
            "",
        ]
    return _write("feedback_requests.md", lines)


def write_summary(payload: dict) -> Path:
    """Small JSON snapshot for the private web dashboard."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = config.DATA_DIR / "summary.json"
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    return path


RUN_STATUS_FILE = "last_run.json"


def read_report(name: str) -> str | None:
    path = config.DATA_DIR / f"{name}.md"
    return path.read_text() if path.exists() else None


def write_run_status(status: dict) -> Path:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = config.DATA_DIR / RUN_STATUS_FILE
    path.write_text(json.dumps(status, indent=1, ensure_ascii=False))
    return path


def read_run_status() -> dict | None:
    path = config.DATA_DIR / RUN_STATUS_FILE
    return json.loads(path.read_text()) if path.exists() else None
