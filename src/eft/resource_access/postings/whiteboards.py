"""Discovery: the job boards of companies on the hiring-without-whiteboards list that are in the UK or remote.

Off unless [whiteboards] has enabled = true and discover = true. The boards are read by the same code as
company_boards.py, and the usual title, place and salary filters apply to every job.

A board is only taken when it is shown to be that company's, because unrelated companies share slugs:
  1. the list itself links to it, or
  2. the company's listed careers page links to or redirects to it (one board, or the one named like the company), or
  3. a board under the company's name exists and its own adverts mention the listed website.
Otherwise it is a miss, and is not looked up again for RETRY_DAYS.

Entries about one team of an employer are only read when the list itself links to the board.

Politeness: at most boards_per_run companies are looked up in a run (one careers page, at most MAX_REDIRECTS
redirects, and GUESSES slugs on three board hosts each), and at most MAX_BOARDS known boards are read. An honest
User-Agent, no retries on lookups.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from eft.contracts import ListedCompany, Posting, board_of, squash
from eft.resource_access import company_directory, raw_store
from eft.resource_access.postings import company_boards
from eft.utilities import config
from eft.utilities.http import POLITE_USER_AGENT, Gateway

NAME = "whiteboards"
RETRY_DAYS = 30
MAX_BOARDS = 150
MAX_REDIRECTS = 4
GUESSES = 2
PAGE_BYTES = 2_000_000
HEADERS = {"User-Agent": POLITE_USER_AGENT}
BOARD_LINK = re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/[\w./?=&-]+|jobs\.(?:lever\.co|ashbyhq\.com)/[\w.-]+")
log = logging.getLogger(__name__)


class Unreachable(Exception):
    """A board host did not answer (network, rate limit or server error): nothing is learned about the company."""


async def _ask(gateway: Gateway, kind: str, slug: str, retries: int) -> httpx.Response:
    url, params = company_boards._board_request(kind, slug)
    try:
        response = await gateway.request("GET", url, key="boards", params=params, retries=retries, timeout=20, headers=HEADERS)
    except httpx.HTTPError as exc:
        raise Unreachable from exc
    if response.status_code == 429 or response.status_code >= 500:
        raise Unreachable
    return response


def _safe(url: str) -> bool:
    """A public web address. The address comes from the list or a page it links to, so local ones are refused."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or parts.username or port not in (None, 80, 443):
        return False
    if "." not in host or host.endswith((".local", ".internal", ".localhost")):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return True
    return False


async def fetch(gateway: Gateway, now: datetime) -> list[Posting]:
    rules = config.WHITEBOARDS
    if not (rules["enabled"] and rules["discover"]):
        return []
    configured = {squash(slug) for slug in config.COMPANY_SLUGS}
    companies = sorted(
        (
            c
            for c in company_directory.load()
            if (c.uk or c.remote)
            and (c.boards or not c.one_team)
            # A board already watched through [companies].slugs is not read twice.
            and configured.isdisjoint([squash(c.name), *(squash(slug) for _, slug in c.boards)])
        ),
        key=lambda c: (not c.uk, not c.boards),  # UK first, then those whose board is already in the list
    )
    cache = company_directory.read_boards()
    stale = (now - timedelta(days=RETRY_DAYS)).isoformat()
    known = [(c, cache[c.name]) for c in companies if cache.get(c.name, {}).get("slug")]
    unknown = [c for c in companies if c.name not in cache or (not cache[c.name].get("slug") and cache[c.name]["checked"] < stale)]
    looked_up = unknown[: max(0, int(rules["boards_per_run"]))]

    reads = [_known(gateway, company, entry["kind"], entry["slug"], now) for company, entry in known[:MAX_BOARDS]]
    searches = [_find(gateway, company, now) for company in looked_up]
    read, searched = await asyncio.gather(asyncio.gather(*reads), asyncio.gather(*searches))

    postings: list[Posting] = []
    for (company, _entry), jobs in zip(known, read, strict=False):
        if isinstance(jobs, Unreachable):
            continue
        if jobs is None:
            cache.pop(company.name)  # the board has gone: look for it again another run
        else:
            postings.extend(jobs)
    found = 0
    for company, result in zip(looked_up, searched, strict=True):
        if result is None:  # not reached: ask again next run
            continue
        kind, slug, jobs = result
        cache[company.name] = {"kind": kind, "slug": slug, "checked": now.isoformat()}
        postings.extend(jobs)
        found += bool(slug)
    company_directory.write_boards(cache)
    log.info(
        "hiring list boards: %d jobs; %d known boards, %d companies looked up, %d boards found, %d still to look up",
        len(postings), len(known), len(looked_up), found, len(unknown) - len(looked_up),
    )  # fmt: skip
    return postings


async def _known(gateway: Gateway, company: ListedCompany, kind: str, slug: str, now: datetime) -> list[Posting] | None | Unreachable:
    try:
        return await _read(gateway, company, kind, slug, now)
    except Unreachable as exc:
        return exc
    except Exception:  # one board in an unexpected shape must not stop the others
        log.warning("board %s/%s not read", kind, slug, exc_info=True)
        return Unreachable()


async def _find(gateway: Gateway, company: ListedCompany, now: datetime) -> tuple[str | None, str | None, list[Posting]] | None:
    """(kind, slug, jobs) of the company's board, (None, None, []) when there is none to be sure of, None when not known."""
    try:
        for kind, slug in company.boards:
            jobs = await _read(gateway, company, kind, slug, now)
            if jobs is not None:
                return kind, slug, jobs
        linked = await _linked_board(gateway, company, now)
        if linked is not None:
            jobs = await _read(gateway, company, *linked, now)
            if jobs is not None:
                return *linked, jobs
        domain = company.site
        if domain is None:
            return None, None, []
        mention = re.compile(rb"(?<![\w-])" + re.escape(domain.encode()) + rb"(?![\w-])", re.I)
        slugs = dict.fromkeys(s for s in (squash(company.name), squash(domain.split(".")[0])) if len(s) >= 3)
        for slug in list(slugs)[:GUESSES]:
            for kind in company_boards.KINDS:
                response = await _ask(gateway, kind, slug, retries=0)
                # Only a proven board is recorded: a rebuild must never read another company's jobs under this name.
                if response.status_code == 200 and mention.search(response.content):
                    jobs = _record_board(company, kind, slug, response.status_code, response.content, now)
                    if jobs is not None:
                        return kind, slug, jobs
    except Unreachable:
        return None
    except Exception:  # one company's odd page or board must not stop the others
        log.warning("board of %s not looked up", company.name, exc_info=True)
        return None
    return None, None, []


async def _linked_board(gateway: Gateway, company: ListedCompany, now: datetime) -> tuple[str, str] | None:
    """The board the company's listed careers page links to or redirects to."""
    url = company.url
    try:
        for _hop in range(MAX_REDIRECTS + 1):
            if board_of(url):
                return board_of(url)
            if not _safe(url):
                return None
            response = await gateway.request("GET", url, key="careers", retries=0, timeout=20, headers=HEADERS, follow_redirects=False)
            if not response.has_redirect_location:
                break
            url = urljoin(url, response.headers["Location"])
        else:
            return None
    except Exception:
        return None
    body = response.content[:PAGE_BYTES]
    query = {"step": "page", "company": company.name}
    raw_store.record("posting", NAME, body, ext="html", fetched_at=now, query=query, status=response.status_code)
    if response.status_code != 200:
        return None
    text = body.decode("utf-8", "replace").replace("\\/", "/")
    links = {board for link in BOARD_LINK.findall(text) if (board := board_of("https://" + link))}
    boards = {(kind, slug.lower()) for kind, slug in links}
    names = {squash(company.name), squash((company.site or "").split(".")[0])} - {""}
    named = [board for board in boards if squash(board[1]) in names]
    if len(named) == 1:
        return named[0]
    # A single board on the company's own site is theirs; on a shared site it could be anyone's.
    return boards.pop() if len(boards) == 1 and company.site else None


async def _read(gateway: Gateway, company: ListedCompany, kind: str, slug: str, now: datetime) -> list[Posting] | None:
    response = await _ask(gateway, kind, slug, retries=1)
    return _record_board(company, kind, slug, response.status_code, response.content, now)


def _record_board(company: ListedCompany, kind: str, slug: str, status: int, body: bytes, now: datetime) -> list[Posting] | None:
    query = {"step": "board", "kind": kind, "slug": slug, "company": company.name}
    raw_store.record("posting", NAME, body, ext="json", fetched_at=now, query=query, status=status)
    return _postings(body, query, status)


def _postings(body: bytes, query: dict[str, Any], status: int) -> list[Posting] | None:
    jobs = company_boards.parse_board(query["kind"], query["slug"], status, body)
    for posting in jobs or []:
        posting.company = query["company"]
    return jobs


def parse_recorded(body: bytes, query: dict[str, Any], status: int | None, now: datetime) -> list[Posting]:
    """Replay of a recorded board (rebuild). A careers page holds no postings."""
    if query.get("step") != "board":
        return []
    return _postings(body, query, status or 0) or []
