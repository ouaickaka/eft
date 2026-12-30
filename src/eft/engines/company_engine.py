"""Engine: which job belongs to a company on the hiring-without-whiteboards list, and what that is worth. Pure: no I/O.

A wrong match tells the candidate something false about an interview, so when unsure there is no match. In order:
  1. the job is on a board known to be the company's;
  2. the job's address is on the company's own website;
  3. the names are the same, the name is distinctive, and the list places the company in the UK or remote.
An entry about one team of an employer is matched by its board only: what it reports is not true of every job there.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from eft.contracts import ListedCompany, board_of, site_of
from eft.utilities import config

BOARD_SOURCES = ("greenhouse", "lever", "ashby")
MAX_RANK_POINTS = 20  # a preference, never enough to stand in for fit
MIN_WORD = 5  # a one-word name shorter than this is matched only by board or website
LEGAL_WORDS = frozenset({"ltd", "limited", "plc", "llc", "inc", "incorporated", "gmbh", "uk"})
# One-word names on the list that are also ordinary words: another employer may well be called the same.
COMMON_WORDS = frozenset(
    """abstract acumen admiral albert allegro applied articulate betterment bramble breather buffer bustle causeway close
    colonist contentful cultivate enigma extend fluidly frappe garner gemini inevitable koala lattice league linear litmus
    mention neoteric nimble nitro nutshell outlandish pager persona plane posit primary progressive proxy reducer remote
    render rever seesaw segment shogun slack splice square stripe tandem tilde timeless truss unboxed verve waymark wheely""".split()
)


def _words(name: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower().replace("&", " and ")
    words = re.findall(r"[a-z0-9]+", plain)
    while len(words) > 1 and words[-1] in LEGAL_WORDS:
        words.pop()
    return words


def _index(pairs: Iterable[tuple[object, ListedCompany]]) -> dict[object, ListedCompany]:
    """Key -> company, leaving out every key that two companies share."""
    found: dict[object, ListedCompany | None] = {}
    for key, company in pairs:
        found[key] = company if found.get(key, company) is company else None
    return {key: company for key, company in found.items() if company is not None}


class Matcher:
    """Built once from the list, asked once for each job. An empty list matches nothing."""

    def __init__(self, companies: list[ListedCompany]) -> None:
        self._boards = _index(((kind, slug.lower()), c) for c in companies for kind, slug in c.boards)
        whole = [c for c in companies if not c.one_team]
        self._sites = _index((c.site, c) for c in whole if c.site)
        # A listed "Name (something)" keeps the bracketed words, so it is not matched by the bare name.
        self._names = _index((tuple(_words(c.name)), c) for c in whole if _words(c.name))

    def find(self, job) -> ListedCompany | None:
        """The listed company a job (a Posting or a StoredJob) is at, or None."""
        urls = [job.url, getattr(job, "apply_url", None)]
        boards = [(kind, slug.lower()) for url in urls if (found := board_of(url)) for kind, slug in [found]]
        if job.source in BOARD_SOURCES and ":" in job.ext_id:
            boards.append((job.source, job.ext_id.split(":", 1)[0].lower()))
        for board in boards:
            if board in self._boards:
                return self._boards[board]
        for url in urls:
            if (site := site_of(url)) in self._sites:
                return self._sites[site]

        words = _words(re.sub(r"\([^)]*\)", " ", job.company))
        company = self._names.get(tuple(words))
        if company is None or not (company.uk or company.remote):
            return None
        if len(words) == 1 and (len(words[0]) < MIN_WORD or words[0] in COMMON_WORDS):
            return None
        # On a board of the same kind as theirs, but another one: a different company with the same name.
        if any(kind == other for kind, _ in boards for other, _ in company.boards):
            return None
        return company

    def matches(self, jobs: Iterable) -> dict[tuple[str, str], ListedCompany]:
        return {job.key: company for job in jobs if (company := self.find(job))}


def rank_points(listed: dict[tuple[str, str], ListedCompany]) -> dict[tuple[str, str], int]:
    """Score points each listed job ranks higher by. Only the order changes: no score, status or rule does."""
    points = max(0, min(MAX_RANK_POINTS, int(config.WHITEBOARDS["rank_points"])))
    return dict.fromkeys(listed, points) if points else {}
