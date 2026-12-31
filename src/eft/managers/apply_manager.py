"""Manager: the apply use cases. dry_run fills an application form and saves a screenshot. submit does the same and then sends
the application, but only when every gate passes. check_routes proves each route can open a form. login runs a route's
login step.

Sequencing lives here. Browsers live behind route adapters (resource_access/application_access.py), answers and gates in
engines/application_engine.py, model calls in decision_access. Nothing here writes a file: application_access writes the
per-job files and the bronze record.

The gates, in the order they run before a submit click (engines/application_engine.refusal): the kill switch (data/STOP),
no earlier application for the job or the same role, no unfinished submit, the daily cap (config [apply] daily_total) and the LinkedIn cap
(linkedin_daily). The answers are checked again against the reviewed fingerprint when the caller passes one (the MCP tool
does), so what the user approved is what is sent.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from eft.contracts import Answer, ApplicationRun, EftError, FormQuestion, StoredJob, is_applied
from eft.engines import application_engine, company_engine, disclosure_engine, screening_engine, selection_engine
from eft.resource_access import application_access, company_directory, decision_access, job_store
from eft.resource_access import applications as route_adapters
from eft.utilities import config

log = logging.getLogger(__name__)
route_adapters.register_all()  # the browser routes, once per process (tests replace the registry itself)
DRY_RUN = "dry_run"
SUBMIT = "submit"
FORM_SCREENSHOT = "form.png"
DIRECT_POOL = "direct"  # the pool an application gets when it was not one of today's picks
TITLE_CHARS, LABEL_CHARS, VALUE_CHARS, ERROR_CHARS = 120, 200, 600, 300  # bounds for what a client may show

Clock = Callable[[], datetime]


@dataclass(frozen=True)
class RouteCheck:
    """One row of `eft apply --check-routes`."""

    route: str
    job_id: str
    questions: int
    answered: int
    unresolved: int
    screenshot: str
    result: str  # PASS or FAIL
    note: str


@dataclass
class _Context:
    db: job_store.JobStore
    decisions: Any
    clock: Clock
    today: str


def _store(store: job_store.JobStore | None) -> job_store.JobStore:
    return store if store is not None else job_store.JobStore()


def _models(decisions):
    """The model module, looked up when the call is made so a test can put a fake in its place."""
    return decisions if decisions is not None else decision_access


def _bank() -> dict[str, Any]:
    return {"profile": config.PROFILE_FIELDS, "answers": config.ANSWERS}


def _jitter() -> float:
    low, high = config.APPLY["delay_seconds"]
    return random.uniform(low, high)


def _route_name(job: StoredJob) -> str:
    adapter = application_access.select_route(job.route_url, job.apply_type)
    return adapter.name if adapter is not None else "manual"


def _targets(db: job_store.JobStore, job_keys: list[tuple[str, str]] | None, today: str, route: str | None) -> list[StoredJob]:
    """The named jobs, or today's picks when none are named. A route filter keeps only jobs that route can apply to."""
    if job_keys is None:
        if not db.plan_exists(today):
            raise EftError(f"no plan for {today} yet: run `eft pick` first, or name a job with --job")
        jobs = [pick.job for pick in db.planned_picks(today)]
    else:
        jobs = []
        for key in job_keys:
            job = db.find_job(key)
            if job is None:
                raise EftError(f"no job with id {key[0]}:{key[1]}; use jobs_search to find valid ids")
            jobs.append(job)
    if route is not None:
        jobs = [job for job in jobs if _route_name(job) == route]
    return jobs


def _cv_for(job: StoredJob) -> Path | None:
    """The job's tailored CV when one was made, else the base CV, else None (file questions then stay unresolved)."""
    if job.tailored_cv and Path(job.tailored_cv).exists():
        return Path(job.tailored_cv)
    return config.BASE_CV_PDF if config.BASE_CV_PDF.exists() else None


def _ask_jev(question: FormQuestion, job: StoredJob, decisions: Any) -> Answer | None:
    """One Jev call that picks an option. A failed call leaves the question for a person; the run goes on."""
    questions, state = application_engine.choice_request(question, job, config.EVIDENCE)
    try:
        answers, _cost = decisions.decide(questions, state)
    except Exception as exc:
        log.warning("jev choice failed for %r: %s", question.label[:60], str(exc)[:120])
        return None
    return application_engine.accept_choice(question, answers)


def _ask_writer(question: FormQuestion, job: StoredJob, decisions: Any) -> Answer | None:
    """The writer's answer, then a Jev fact-check of it. Either step failing leaves the question for a person."""
    try:
        text = decisions.write(application_engine.writer_prompt(question, job, config.EVIDENCE))
        answer = application_engine.parse_answer(text)
        if answer is None:
            return None
        advert = screening_engine.with_spec(job.description, job.spec_text)
        questions, state = application_engine.fact_check_request(answer, config.EVIDENCE, advert)
        results, _cost = decisions.decide(questions, state)
    except Exception as exc:
        log.warning("writer failed for %r: %s", question.label[:60], str(exc)[:120])
        return None
    confidence = application_engine.accept_fact_check(results)
    return Answer(question.id, answer, "writer", confidence) if confidence is not None else None


def _answer(job: StoredJob, questions: list[FormQuestion], decisions: Any, cv: Path | None) -> tuple[list[Answer], list[FormQuestion]]:
    """Every question's answer, in form order, and the questions that stay blank."""
    answers, _unresolved, needs_jev, needs_writer = application_engine.resolve(
        questions, job, config.EVIDENCE, _bank(), cv_path=str(cv) if cv else None
    )
    found = {answer.question_id: answer for answer in answers}
    for question in needs_jev:
        answer = _ask_jev(question, job, decisions)
        if answer is not None:
            found[question.id] = answer
    for question in needs_writer:
        answer = _ask_writer(question, job, decisions)
        if answer is not None:
            found[question.id] = answer
    ordered = [found[question.id] for question in questions if question.id in found]
    left = [question for question in questions if question.id not in found]
    return ordered, left


def _unrecorded(db: job_store.JobStore) -> list[dict[str, Any]]:
    """Send records with no application in the warehouse: its run died before the warehouse was stored, or nobody knows
    whether the application went out. Either way it counts as sent."""
    return [record for record in application_access.send_records() if not db.job_is_applied(record["key"])]


def _recover_sends(db: job_store.JobStore) -> None:
    """Put the applications known to be sent back into a warehouse that lost them."""
    for record in _unrecorded(db):
        job = db.find_job(record["key"])
        if record["state"] != "sent" or job is None:
            continue
        db.record_submission(
            job.key,
            applied_on=record["at"][:10],
            route=record["route"],
            evidence="",
            arm=selection_engine.arm_of(job),
            pool=DIRECT_POOL,
        )


def _applied_on(db: job_store.JobStore, day: str) -> list[StoredJob]:
    """What the daily caps count: the day's applications, and that day's sends the warehouse does not have."""
    others = [
        StoredJob(*record["key"], title=record["title"], company=record["company"], apply_type=record["apply_type"])
        for record in _unrecorded(db)
        if record["at"][:10] == day
    ]
    return [*db.applications_applied_on(day), *others]


def _refusal(ctx: _Context, job: StoredJob, applied_today: list[StoredJob]) -> str | None:
    return application_engine.refusal(
        job,
        applied_today=applied_today,
        already_applied=ctx.db.job_is_applied(job.key)
        or is_applied(job.status)
        or _already_applied_role(job, [(r["company"], r["title"]) for r in _unrecorded(ctx.db) if r["key"] != job.key]),
        in_progress=application_access.submission_in_progress(job.key),
        stopped=application_access.kill_switch_engaged(),
        daily_total=selection_engine.DAILY_TOTAL,
        linkedin_daily=selection_engine.LINKEDIN_CAP,
    )


def _keep(ctx: _Context, run: ApplicationRun, job: StoredJob, mode: str) -> None:
    """Every run is recorded: data/applications/<job>/run.json and the bronze layer."""
    record = application_engine.record(run, job, mode=mode, at=ctx.clock().isoformat(timespec="seconds"))
    application_access.write_run(run.job_key, record, source=run.route)


def _close(adapter: Any) -> None:
    try:
        adapter.close()
    except Exception as exc:  # closing is cleanup; a failure here must not hide the run's result
        log.warning("closing route %s failed: %s", adapter.name, str(exc)[:120])


def _submit(adapter: Any, run: ApplicationRun, job: StoredJob, ctx: _Context, applied_today: list[StoredJob]) -> None:
    """The one place a submit click happens. The send record is stored first, and marked sent once the result is known."""
    key = job.key
    record = {
        "job": f"{key[0]}:{key[1]}",
        "company": job.company,
        "title": job.title,
        "apply_type": job.apply_type,
        "at": ctx.clock().isoformat(timespec="seconds"),
        "route": adapter.name,
    }
    application_access.write_submitting(key, record)
    evidence = json.loads(json.dumps(dict(adapter.submit()), default=str))  # plain data, so the record can always be written
    path = application_access.write_evidence(key, evidence)
    run.evidence = {**evidence, "file": str(path)}
    if evidence.get("email_code"):
        application_access.clear_submitting(key)
        raise EftError(
            f"{adapter.name}: the site emailed a security code and waits for it; apply by hand (the answers are "
            f"in the run record); not recorded as applied"
        )
    if evidence.get("captcha") and not evidence.get("confirmed"):
        application_access.clear_submitting(key)
        raise EftError(
            f"{adapter.name}: the site asked for a CAPTCHA after Submit; the bot does not solve them, so apply "
            f"by hand (every answer is in the run record); not recorded as applied"
        )
    if evidence.get("form_still_open") and not evidence.get("confirmed"):
        application_access.clear_submitting(key)
        raise EftError(
            f"{adapter.name}: the site did not accept the form (it is still open after Submit); not recorded as "
            f"applied, so it can be tried again; see {evidence.get('screenshot') or path}"
        )
    ctx.db.record_submission(
        key,
        applied_on=ctx.today,
        route=adapter.name,
        evidence=str(path),
        arm=selection_engine.arm_of(job),
        pool=DIRECT_POOL,
    )
    application_access.mark_sent(key, record)
    applied_today.append(job)
    run.status = "submitted"


def _add_later_steps(run: ApplicationRun, adapter: Any) -> None:
    """Questions a route found on steps after the first (LinkedIn) join the run, with the answers it gave them."""
    later_questions = list(getattr(adapter, "extra_questions", []) or [])
    if not later_questions:
        return
    later_answers = list(getattr(adapter, "extra_answers", []) or [])
    got = {answer.question_id for answer in later_answers}
    run.questions += later_questions
    run.answers += later_answers
    run.unresolved += [question for question in later_questions if question.id not in got]


def _set_aside(run: ApplicationRun, unfilled: list[FormQuestion]) -> None:
    """Answers the form would not take (a typeahead with no matching option, say): they leave the answers and become blanks,
    so the run is needs_review and its record says which fields a person must complete.
    An optional equal-opportunity question the form would not take is simply left blank: blank is a valid answer there.
    """
    gone = {question.id for question in unfilled}
    run.answers = [answer for answer in run.answers if answer.question_id not in gone]
    blocking = [question for question in unfilled if question.required or not application_engine.is_equal_opportunity(question)]
    run.unresolved = [*run.unresolved, *blocking]
    run.not_filled = [question.label for question in blocking]


def _run_one(
    job: StoredJob,
    *,
    mode: str,
    ctx: _Context,
    applied_today: list[StoredJob],
    expected: str | None = None,
    pace: Callable[[], None] | None = None,
    probe: bool = False,
) -> ApplicationRun:
    """One job through one route. Always ends with a recorded run. Only mode SUBMIT can reach a submit click."""
    key = job.key
    adapter = application_access.select_route(job.route_url, job.apply_type)
    if adapter is None:
        run = ApplicationRun(key, "manual", "manual", error="no route for this advert: apply by hand")
        _keep(ctx, run, job, mode)
        return run

    run = ApplicationRun(key, adapter.name, "failed")
    try:
        if mode == SUBMIT:
            reason = _refusal(ctx, job, applied_today)
            if reason:
                raise EftError(reason)
            if pace is not None:
                pace()
        adapter.open(job)
        run.questions = list(adapter.read_questions())
        cv = _cv_for(job)
        run.answers, run.unresolved = _answer(job, run.questions, ctx.decisions, cv)
        run.cv_path = str(cv) if cv else None
        if hasattr(adapter, "answerer"):  # a route with later steps (LinkedIn) asks for those steps' answers as it reaches them
            adapter.answerer = lambda questions: _answer(job, questions, ctx.decisions, cv)[0]
        try:
            unfilled = list(adapter.fill(run.answers, cv) or [])
        finally:  # a walk that stopped on a later step still records the questions it reached, and what was answered
            _add_later_steps(run, adapter)
        if unfilled:
            _set_aside(run, unfilled)
        shot = application_access.screenshot_path(key, FORM_SCREENSHOT)
        adapter.screenshot(shot)
        run.screenshots = [str(shot)]
        if probe:
            run.submit_located = bool(adapter.submit_button_found())
        run.status = "needs_review" if run.not_filled else application_engine.status_for(run.unresolved)
        if expected is not None and application_engine.fingerprint(run) != expected:
            raise EftError("the answers changed since they were reviewed; run the dry run again and review them")
        if mode == SUBMIT and run.status == "filled":
            reason = _refusal(ctx, job, applied_today)  # again: the kill switch may have been switched on while the form was open
            if reason:
                raise EftError(reason)
            _submit(adapter, run, job, ctx, applied_today)
    except EftError as exc:
        run.status = "failed"
        run.error = str(exc)
    except Exception as exc:  # a route that breaks must not take the batch down with it
        log.exception("apply %s:%s via %s failed", key[0], key[1], adapter.name)
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {str(exc)[:300]}"
    finally:
        _close(adapter)
    _keep(ctx, run, job, mode)
    log.info("apply %s:%s via %s: %s", key[0], key[1], adapter.name, run.status)
    return run


def dry_run(
    job_keys: list[tuple[str, str]] | None = None,
    *,
    route: str | None = None,
    store: job_store.JobStore | None = None,
    decisions=None,
    clock: Clock = datetime.now,
) -> list[ApplicationRun]:
    """Fill each application form and save a screenshot. Never submits. job_keys None means today's picks."""
    db = _store(store)
    ctx = _Context(db, _models(decisions), clock, clock().date().isoformat())
    jobs = _targets(db, job_keys, ctx.today, route)
    return [_run_one(job, mode=DRY_RUN, ctx=ctx, applied_today=[]) for job in jobs]


def submit(
    job_keys: list[tuple[str, str]] | None = None,
    *,
    route: str | None = None,
    expect: dict[tuple[str, str], str] | None = None,
    store: job_store.JobStore | None = None,
    decisions=None,
    clock: Clock = datetime.now,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = _jitter,
) -> list[ApplicationRun]:
    """Fill and submit each application that passes the gates. `expect` maps a job key to the fingerprint the user reviewed:
    a job whose answers now differ is not sent. Waits a random 30 to 120 seconds before each submission after the first."""
    db = _store(store)
    ctx = _Context(db, _models(decisions), clock, clock().date().isoformat())
    _recover_sends(db)
    jobs = _targets(db, job_keys, ctx.today, route)
    applied_today = _applied_on(db, ctx.today)
    submitted = [0]

    def pace() -> None:
        if submitted[0]:
            delay = jitter()
            log.info("waiting %.0f s before the next application", delay)
            sleep(delay)

    runs = []
    for job in jobs:
        run = _run_one(
            job,
            mode=SUBMIT,
            ctx=ctx,
            applied_today=applied_today,
            expected=(expect or {}).get(job.key),
            pace=pace,
        )
        if run.status == "submitted":
            submitted[0] += 1
        runs.append(run)
    return runs


# A job whose last run ended like this is not tried again by `auto`: a person has to act (or the site blocks the bot).
_HAND_ONLY = re.compile(
    r"apply by hand|CAPTCHA|no Easy Apply|blocks automated|no route|did not accept|with no answer|security code", re.IGNORECASE
)
_UK = re.compile(
    r"\b(uk|united kingdom|england|scotland|wales|britain|london|birmingham|manchester|leeds|bristol|midlands|emea|europe|"
    rf"{re.escape(config.LOCATION['town'])})\b",
    re.IGNORECASE,
)
_ELSEWHERE = re.compile(
    r"\b(united states|usa|us|canada|france|germany|spain|netherlands|poland|india|australia|"
    r"singapore|toronto|new york|san francisco|berlin|paris|amsterdam)\b",
    re.IGNORECASE,
)
AUTO_MAX_TRIES = 45  # forms opened in one auto run at most, so a day of hard forms cannot run for hours


def _suits_location(job: StoredJob) -> bool:
    """UK, or remote without naming only other countries ("Remote, France; Remote, Germany" is out)."""
    place = job.location or ""
    if _UK.search(place):
        return True
    return bool(re.search(r"\bremote\b", place, re.IGNORECASE)) and not _ELSEWHERE.search(place)


def _norm_role_text(value: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (value or "").lower()).strip()


def _norm_company(value: str) -> str:
    text = _norm_role_text(value)
    return re.sub(r"\b(ltd|limited|plc|inc|llc|group)\b", "", text).strip()


def _req_id(title: str) -> str | None:
    match = re.search(r"\(\s*(\d{5,})\s*\)", title or "")
    return match.group(1) if match else None


def _same_role(company_a: str, title_a: str, company_b: str, title_b: str) -> bool:
    """Conservative duplicate-role check: same company and same title, shared requisition id, or a long title contained."""
    if not company_a or _norm_company(company_a) != _norm_company(company_b):
        return False
    a, b = _norm_role_text(title_a), _norm_role_text(title_b)
    if not a or not b:
        return False
    if a == b or (_req_id(title_a) and _req_id(title_a) == _req_id(title_b)):
        return True
    short, long = sorted((a, b), key=len)
    return len(short) >= 18 and f" {short} " in f" {long} "


def _already_applied_role(job: StoredJob, applied_roles: list[tuple[str, str]]) -> bool:
    return any(_same_role(job.company or "", job.title or "", company, title) for company, title in applied_roles)


def _needs_review_same_bank(last: dict[str, Any]) -> bool:
    """A needs_review run with required blanks, unchanged since the answer bank last changed (preflight skip)."""
    if last.get("status") != "needs_review" or last.get("bank_version") != application_engine.bank_version():
        return False
    return bool(last.get("not_filled")) or any(q.get("required") for q in (last.get("unresolved") or []))


def auto_candidates(db: job_store.JobStore) -> list[StoredJob]:
    """Shortlisted jobs a working route can apply to, not applied yet, in a suitable place, best score first. A job whose
    last run needs a person (apply by hand, a CAPTCHA, or the same unanswered questions) is left out."""
    seen: set[tuple[str, str]] = set()
    applied_roles = [*db.applied_company_titles(), *((r["company"], r["title"]) for r in _unrecorded(db))]
    jobs = []
    for job in [*db.screened_shortlist(), *db.shortlist()]:
        if job.key in seen or db.job_is_applied(job.key) or _route_name(job) in (None, "manual"):
            continue
        if application_access.submission_in_progress(job.key):
            continue
        seen.add(job.key)
        if not _suits_location(job) or _already_applied_role(job, applied_roles):
            continue
        last = application_access.read_run(job.key) or {}
        if _HAND_ONLY.search(str(last.get("error") or "")) or _needs_review_same_bank(last):
            continue
        jobs.append(job)
    points = company_engine.rank_points(company_engine.Matcher(company_directory.load()).matches(jobs))
    return sorted(jobs, key=lambda job: -((job.final_score or 0) + points.get(job.key, 0)))


def auto(
    *,
    store: job_store.JobStore | None = None,
    decisions=None,
    clock: Clock = datetime.now,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] = _jitter,
    max_sent: int | None = None,
) -> list[ApplicationRun]:
    """Apply, unattended, to the best jobs a route can take until today's cap is reached (or max_sent sent this run, so a
    day's sending can be split across runs). Each job is filled and sent only
    when every required answer is in (the same gates as submit); the rest are recorded and skipped."""
    db = _store(store)
    ctx = _Context(db, _models(decisions), clock, clock().date().isoformat())
    _recover_sends(db)
    applied_today = _applied_on(db, ctx.today)
    application_access.check_send_records_can_be_stored()  # before any form is filled for nothing
    runs: list[ApplicationRun] = []
    sent = [0]
    tried_by_route: dict[str, int] = {}
    route_caps = config.APPLY.get("max_tries_per_route", {})

    def pace() -> None:
        if sent[0]:
            sleep(jitter())

    for job in auto_candidates(db)[:AUTO_MAX_TRIES]:
        if len(applied_today) >= selection_engine.DAILY_TOTAL or (max_sent is not None and sent[0] >= max_sent):
            break
        route_name = _route_name(job) or "manual"
        cap = route_caps.get(route_name)
        if cap is not None and tried_by_route.get(route_name, 0) >= int(cap):
            continue
        tried_by_route[route_name] = tried_by_route.get(route_name, 0) + 1
        run = _run_one(job, mode=SUBMIT, ctx=ctx, applied_today=applied_today, pace=pace)
        if run.status == "submitted":
            sent[0] += 1
        runs.append(run)
    log.info("auto: %d sent, %d tried, %d applied today", sent[0], len(runs), len(applied_today))
    return runs


def _job_for_route(db: job_store.JobStore, name: str) -> StoredJob | None:
    """A job this route can apply to: the screened shortlist first, then the rest of the shortlist."""
    for job in [*db.screened_shortlist(), *db.shortlist()]:
        if _route_name(job) == name:
            return job
    return None


def _check_row(route: str, job: StoredJob, run: ApplicationRun) -> RouteCheck:
    job_id = f"{job.source}:{job.ext_id}"
    shot = run.screenshots[0] if run.screenshots else "-"
    if run.error:
        problems = [run.error]
    else:
        problems = []
        if not run.questions:
            problems.append("no questions read")
        required = application_engine.blocking(run.unresolved)
        if required:
            problems.append(f"{len(required)} required question(s) without an answer")
        if run.not_filled:
            problems.append(f"{len(run.not_filled)} answer(s) did not go into the form")
        if not run.submit_located:
            problems.append("submit button not found")
    notes = problems or ["form opened, questions read, submit button found"]
    free_text = [question for question in run.unresolved if application_engine.is_free_text(question)]
    if free_text and not problems:
        notes.append(f"{len(free_text)} free-text question(s) pending")
    return RouteCheck(
        route=route,
        job_id=job_id,
        questions=len(run.questions),
        answered=len(run.answers),
        unresolved=len(run.unresolved),
        screenshot=shot,
        result="FAIL" if problems else "PASS",
        note="; ".join(notes),
    )


def check_routes(
    *,
    store: job_store.JobStore | None = None,
    decisions=None,
    clock: Clock = datetime.now,
) -> list[RouteCheck]:
    """One dry run per registered route, on one job of that route. PASS: the form opened, its questions were read, the
    required ones are answered (free-text ones may still be pending) and the submit button was found. Never submits."""
    db = _store(store)
    ctx = _Context(db, _models(decisions), clock, clock().date().isoformat())
    rows = []
    for adapter in application_access.routes():
        job = _job_for_route(db, adapter.name)
        if job is None:
            rows.append(RouteCheck(adapter.name, "-", 0, 0, 0, "-", "FAIL", "no shortlisted job of this route in the warehouse"))
            continue
        run = _run_one(job, mode=DRY_RUN, ctx=ctx, applied_today=[], probe=True)
        rows.append(_check_row(adapter.name, job, run))
    return rows


def check_url(
    url: str,
    *,
    store: job_store.JobStore | None = None,
    decisions=None,
    clock: Clock = datetime.now,
) -> RouteCheck:
    """One dry run on any live advert, by its address: to test a route that has no shortlisted job. Never submits. The
    job is not added to the warehouse; its run is recorded under data/applications/url-<hash>/ like any other."""
    db = _store(store)
    ctx = _Context(db, _models(decisions), clock, clock().date().isoformat())
    job = StoredJob(
        "url",
        hashlib.sha256(url.encode()).hexdigest()[:12],
        title="(advert by address)",
        url=url,
        apply_type="linkedin_easy_apply" if "linkedin.com/jobs/view/" in url else "external",
    )
    adapter = application_access.select_route(job.route_url, job.apply_type)
    if adapter is None:
        return RouteCheck(
            "manual", f"url:{job.ext_id}", 0, 0, 0, "-", "FAIL", "no route takes this address: it would be applied to by hand"
        )
    run = _run_one(job, mode=DRY_RUN, ctx=ctx, applied_today=[], probe=True)
    return _check_row(adapter.name, job, run)


def login(route_name: str) -> None:
    """Run a route's login step (for routes that keep a session). A route without one says so."""
    adapter = application_access.route_named(route_name)
    step = getattr(adapter, "login", None)
    if not callable(step):
        raise EftError(f"route {route_name!r} has no login step")
    try:
        step()
    finally:
        _close(adapter)


def review_for(key: tuple[str, str]) -> dict[str, Any] | None:
    """The latest recorded run for a job (what the user reviews before a submit), or None."""
    return application_access.read_run(key)


def check_submit_allowed(key: tuple[str, str], *, store: job_store.JobStore | None = None, clock: Clock = datetime.now) -> None:
    """Raise EftError with the reason when this job may not be submitted now. Asked before the user is, so nobody is
    asked to approve something the gates would refuse."""
    db = _store(store)
    job = db.find_job(key)
    if job is None:
        raise EftError(f"no job with id {key[0]}:{key[1]}; use jobs_search to find valid ids")
    ctx = _Context(db, _models(None), clock, clock().date().isoformat())
    reason = _refusal(ctx, job, _applied_on(db, ctx.today))
    if reason:
        raise EftError(reason)


def view_of(record: dict[str, Any]) -> dict[str, Any]:
    """What a client may show of one recorded run: contact details redacted, third-party text cleaned and bounded, and
    paths kept under data/. Form labels and advert titles are third-party text, so they are cleaned like any other."""
    labels = {question["id"]: question["label"] for question in record["questions"]}
    evidence = record.get("evidence") or {}
    return {
        "job_id": record["job"],
        "route": record["route"],
        "status": record["status"],
        "mode": record["mode"],
        "title": _text(record["title"], TITLE_CHARS),
        "company": _text(record["company"], TITLE_CHARS),
        "questions": len(record["questions"]),
        "answers": [
            {
                "label": _text(labels.get(answer["question_id"], ""), LABEL_CHARS),
                "value": _text(answer["value"], VALUE_CHARS),
                "source": answer["source"],
                "confidence": answer["confidence"],
            }
            for answer in record["answers"]
        ],
        "blank": [{"label": _text(question["label"], LABEL_CHARS), "required": question["required"]} for question in record["unresolved"]],
        "cv_pdf": _under_data(record["cv_path"]),
        "screenshot": _under_data(record["screenshots"][0]) if record["screenshots"] else None,
        "submitted": record["status"] == "submitted",
        "evidence": _under_data(evidence.get("file")),
        "error": _text(record["error"], ERROR_CHARS) if record["error"] else None,
    }


def _text(value: str, limit: int) -> str:
    text, _truncated = disclosure_engine.clean_text(value, limit)
    return text


def _under_data(path: str | None) -> str | None:
    """A path relative to data/ when it is there; a file that lives elsewhere (the base CV) is shown by name only."""
    if not path:
        return None
    try:
        return str(Path(path).relative_to(config.DATA_DIR))
    except ValueError:
        return Path(path).name
