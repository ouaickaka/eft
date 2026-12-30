"""ResourceAccess: the hiring-without-whiteboards community list, companies that interview with real work.

Source: https://github.com/poteto/hiring-without-whiteboards (MIT). The list is one README of lines
"- [Company](careers url) | places | interview process". It is text from strangers: it is cleaned and bounded here, shown
as a report by the list, and never used as an instruction.

Each fetch is recorded in bronze (kind `directory`). `load` reads the newest recorded copy that parses as the list, so it
works offline and while GitHub is down. data/directory_boards.json keeps the job board found for each company (see
postings/whiteboards.py).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from eft.contracts import ListedCompany, board_of
from eft.resource_access import raw_store
from eft.resource_access.location_text import is_uk, remote_closed_to_uk
from eft.utilities import config
from eft.utilities.http import POLITE_USER_AGENT, Gateway

KIND = "directory"
SOURCE = "whiteboards"
LIST_URL = "https://raw.githubusercontent.com/poteto/hiring-without-whiteboards/master/README.md"
MIN_ENTRIES = 100  # fewer than this is not the list (a moved or broken page): keep the earlier copy
PROCESS_LIMIT = 600
SECTION = re.compile(r"^## (0 - 9|[A-Z] - .{1,3})\s*$")
ENTRY = re.compile(r"^- \[(?P<name>.+?)\]\((?P<url>https?://[^\s)]+(?:\([^\s)]*\))?)\)\s*\|(?P<rest>.*)$")
MARKDOWN_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
TAG = re.compile(r"<[^>]*>")
US_STATE = re.compile(r",\s*(?!UK\b|GB\b)[A-Z]{2}\b")  # "Cambridge, MA" is not Cambridge
log = logging.getLogger(__name__)


def _clean(text: str, limit: int) -> str:
    plain = TAG.sub(" ", MARKDOWN_LINK.sub(r"\1", text))
    return " ".join("".join(c if c.isprintable() else " " for c in plain).split())[:limit].rstrip()


def _where(places: str) -> tuple[bool, bool]:
    """(names a UK place, remote and open to the UK)."""
    uk = remote = False
    for segment in re.split(r"[/;&]|\bor\b", places):
        text = re.sub(r"\bnew york\b", "", segment, flags=re.I)  # not York
        if "remote" in text.lower():
            remote = remote or not remote_closed_to_uk(text)
        if is_uk(text) and not US_STATE.search(text):
            uk = True
    return uk, remote


def parse(markdown: str) -> tuple[list[ListedCompany], list[str]]:
    """(companies, lines of the company sections that could not be read)."""
    companies: list[ListedCompany] = []
    skipped: list[str] = []
    inside = False
    for line in markdown.splitlines():
        if line.startswith("## "):
            inside = SECTION.match(line) is not None
            continue
        if not inside or not line.strip():
            continue
        match = ENTRY.match(line.strip())
        if not match:
            skipped.append(line)
            continue
        places, _, process = match["rest"].partition("|")
        uk, remote = _where(places)
        board = board_of(match["url"])
        companies.append(
            ListedCompany(
                name=_clean(match["name"], 100),
                url=match["url"],
                places=_clean(places, 200),
                process=_clean(process, PROCESS_LIMIT),
                uk=uk,
                remote=remote,
                boards=(board,) if board else (),
            )
        )
    return companies, skipped


async def refresh(gateway: Gateway, now: datetime) -> None:
    """Fetch the list and record it. Never raises: when it cannot be had, the recorded copy stays in use."""
    try:
        response = await gateway.request("GET", LIST_URL, key=SOURCE, retries=1, timeout=30, headers={"User-Agent": POLITE_USER_AGENT})
        # One record a day, so that the newest row is always the last copy seen.
        query = {"date": now.date().isoformat()}
        raw_store.record(KIND, SOURCE, response.content, ext="md", fetched_at=now, query=query, status=response.status_code)
        companies, skipped = parse(response.content.decode("utf-8", "replace"))
        if response.status_code != 200 or len(companies) < MIN_ENTRIES:
            log.warning("hiring list: HTTP %s with %d entries, using the earlier copy", response.status_code, len(companies))
        else:
            log.info("hiring list: %d companies, %d lines not read", len(companies), len(skipped))
    except Exception as exc:  # GitHub down, offline run: discovery and ranking go on with what is recorded
        log.warning("hiring list not fetched (%s), using the recorded copy", type(exc).__name__)


def last_good() -> tuple[raw_store.RawRecord, list[ListedCompany]] | None:
    """The newest recorded copy that reads as the list, parsed."""
    for record in reversed(raw_store.records(KIND)):
        if record.status == 200:
            companies, _skipped = parse(raw_store.read(record).decode("utf-8", "replace"))
            if len(companies) >= MIN_ENTRIES:
                return record, companies
    return None


def load() -> list[ListedCompany]:
    """The listed companies, each with the boards known to be theirs. Empty when the feature is off or nothing is recorded."""
    if not config.WHITEBOARDS["enabled"]:
        return []
    found = last_good()
    if found is None:
        return []
    known = read_boards()
    result = []
    for company in found[1]:
        entry = known.get(company.name) or {}
        board = (entry.get("kind"), entry.get("slug"))
        if all(board) and board not in company.boards:
            company = ListedCompany(**{**company.__dict__, "boards": (*company.boards, board)})
        result.append(company)
    return result


def boards_file():
    return config.DATA_DIR / "directory_boards.json"


def read_boards() -> dict[str, dict]:
    path = boards_file()
    return json.loads(path.read_text()) if path.exists() else {}


def write_boards(boards: dict[str, dict]) -> None:
    path = boards_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(boards, indent=1, sort_keys=True))
