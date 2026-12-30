"""The hiring-without-whiteboards list: reading it, matching jobs to it without mistakes, ranking, and finding boards.

No network. The list and the boards are invented.
"""

from datetime import timedelta

import httpx
import pytest

from eft.contracts import ListedCompany, board_of
from eft.engines import company_engine, selection_engine
from eft.managers import apply_manager, ops_manager, query_manager, search_manager
from eft.resource_access import company_directory, postings_access, raw_store
from eft.resource_access.postings import whiteboards
from eft.utilities import config, http
from tests.conftest import NOW, job, posting

LIST = """# Hiring Without Whiteboards

- [An article](https://example.test/article)

## A - C

- [Able](https://able.example/careers) | Lima, PE / Remote | Coding interview
- [Acme Robotics](https://acmerobotics.example/careers) | London, UK | Pairing on a [real task](https://x.example) | then <b>a chat</b>
- [Brightwell](https://job-boards.greenhouse.io/brightwell) | Leeds, UK; Remote | Take home
- [Cobalt](https://cobalt.example/jobs) | Cambridge, MA | Pairing

## Y - \\#

- [Zephyrine](https://zephyrine.example) | New York, NY / Remote (US only)
- broken line

## Also see:

- [Not a company](https://example.test/x) | London | nothing
"""


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(company_directory, "MIN_ENTRIES", 3)
    rules = {"enabled": True, "discover": False, "rank_points": 5, "boards_per_run": 25}
    monkeypatch.setattr(config, "WHITEBOARDS", rules)
    monkeypatch.setattr(config, "COMPANY_SLUGS", [])
    return rules


def record_list(text=LIST, status=200, when=NOW):
    raw_store.record(
        "directory", "whiteboards", text.encode(), ext="md", fetched_at=when, query={"date": when.date().isoformat()}, status=status
    )


def names(companies):
    return [c.name for c in companies]


def test_the_list_is_parsed_and_unreadable_lines_are_counted():
    companies, skipped = company_directory.parse(LIST)
    assert names(companies) == ["Able", "Acme Robotics", "Brightwell", "Cobalt", "Zephyrine"]
    assert skipped == ["- broken line"]
    by_name = {c.name: c for c in companies}
    assert by_name["Acme Robotics"].process == "Pairing on a real task | then a chat"
    assert by_name["Zephyrine"].process == ""
    assert by_name["Brightwell"].boards == (("greenhouse", "brightwell"),)
    assert {c.name for c in companies if c.uk} == {"Acme Robotics", "Brightwell"}  # not Cambridge, MA and not New York
    assert {c.name for c in companies if c.remote} == {"Able", "Brightwell"}  # not "Remote (US only)"


def test_board_addresses_are_recognised():
    assert board_of("https://boards.greenhouse.io/embed/job_board?for=acme") == ("greenhouse", "acme")
    assert board_of("https://jobs.lever.co/acme/1234") == ("lever", "acme")
    assert board_of("https://jobs.ashbyhq.com.evil.test/acme") is None
    assert board_of("https://example.test/jobs.lever.co/acme") is None


def listed(name="Acme Robotics", url="https://acmerobotics.example/careers", **fields):
    return ListedCompany(name, url, "London, UK", "Pairing", **{"uk": True, **fields})


@pytest.mark.parametrize(
    ("employer", "company", "expected"),
    [
        ("Acme Robotics Ltd", listed(), True),
        ("ACME Robotics (UK)", listed(), True),
        ("Acme", listed(), False),  # part of the name is not the name
        ("Acme Robotics Recruitment", listed(), False),
        ("Able", listed("Able", "https://able.example"), False),  # short
        ("Linear", listed("Linear", "https://linear.example"), False),  # an ordinary word
        ("Brightwell", listed("Brightwell", "https://brightwell.example"), True),  # one distinctive word
        ("Brightwell", listed("Brightwell", "https://brightwell.example", uk=False), False),  # listed somewhere else
        ("Facebook", listed("Facebook (Front End Engineer)", "https://facebook.example"), False),  # one team only
    ],
)
def test_names_match_only_when_sure(employer, company, expected):
    found = company_engine.Matcher([company]).find(job(company=employer, url="https://www.reed.co.uk/jobs/1"))
    assert (found is not None) is expected


def test_the_companys_website_or_board_is_enough_and_a_different_board_rules_it_out():
    able = listed("Able", "https://www.able.example/careers", boards=(("lever", "able-hq"),))
    matcher = company_engine.Matcher([able])
    assert matcher.find(job(company="Able", url="https://able.example/jobs/1")) is able
    assert matcher.find(job(company="whatever", url="https://jobs.lever.co/able-hq/9")) is able
    assert matcher.find(job(company="able-hq", source="lever", ext_id="able-hq:9", url=None)) is able
    assert matcher.find(job(company="Able", url="https://notable.example/jobs/1")) is None
    two_words = listed(boards=(("lever", "acme-robotics"),))
    assert company_engine.Matcher([two_words]).find(job(company="Acme Robotics", url="https://jobs.lever.co/other/1")) is None


def test_an_entry_about_one_team_is_not_matched_by_name_or_website():
    team = listed("Acme Robotics Java Team", boards=(("lever", "acme-java"),))
    matcher = company_engine.Matcher([team])
    assert matcher.find(job(company="Acme Robotics Java Team", url="https://acmerobotics.example/jobs/1")) is None
    assert matcher.find(job(company="x", url="https://jobs.lever.co/acme-java/1")) is team


def test_a_shared_site_says_nothing_about_the_company():
    for theirs, other in [
        ("https://github.com/brightwell/jobs", "https://github.com/other/jobs"),
        ("https://jobs.hiringhost.example/brightwell", "https://jobs.hiringhost.example/other"),  # a host nobody listed
    ]:
        company = listed("Brightwell", theirs)
        assert company_engine.Matcher([company]).find(job(company="Other", url=other)) is None


def test_the_list_being_down_or_broken_keeps_the_last_good_copy(on, data_dir):
    record_list(when=NOW - timedelta(days=200))
    for answer in (httpx.Response(503), httpx.Response(200, text="moved"), httpx.ConnectError("down")):

        def handler(request, answer=answer):
            if isinstance(answer, Exception):
                raise answer
            return answer

        http.run(lambda gw: company_directory.refresh(gw, NOW), transport=httpx.MockTransport(handler))
        assert len(company_directory.load()) == 5
    ops_manager.prune_bronze(days=30, now=NOW)
    assert len(company_directory.load()) == 5  # prune never takes the copy in use


def test_off_leaves_ranking_and_output_as_they_were(store, data_dir, on):
    record_list()
    listed_job = posting(ext_id="a", title="AI Engineer", company="Acme Robotics")
    other = posting(ext_id="b", title="AI Engineer", company="Other Widgets", location="Remote UK, Leeds")

    class Postings:
        async def fetch_postings(self, gateway, names, now):
            return postings_access.PostingBatch([listed_job, other], [])

    class Directory:
        refresh = staticmethod(lambda gateway, now: pytest.fail("the list is not fetched when off"))
        load = staticmethod(company_directory.load)

    def shortlist():
        search_manager.discover(store=store, postings=Postings(), directory=Directory, now=NOW)
        return (data_dir / "shortlist.md").read_text()

    on["enabled"] = False
    off = shortlist()
    assert "✓" not in off and "whiteboards" not in off
    assert company_directory.load() == []
    found = query_manager.search(store=store)
    assert [j["company"] for j in found["jobs"]] == ["Other Widgets", "Acme Robotics"]
    assert not any("interview_listed" in j for j in found["jobs"])


def screened(ext_id, company, fit=3.0, **fields):
    return job(ext_id=ext_id, company=company, title=f"AI Engineer {ext_id}", jev_fit=fit, ats_score_tailored=80, ats_done=True, **fields)


def test_the_preference_reorders_a_draw_without_touching_rules_pools_or_arms(on):
    jobs = [screened(str(i), "Acme Robotics" if i % 2 else "Other") for i in range(40)]
    red = screened("red", "Acme Robotics", jev_redflag=0.9)
    exploit, explore = selection_engine.eligible([*jobs, red], set())
    assert red not in exploit + explore
    plain = selection_engine.draw(exploit, explore, {}, "2026-05-10")
    boosted = selection_engine.draw(exploit, explore, {}, "2026-05-10", {j.key: 5 for j in jobs[1::2]})
    before = {p.job.key: (p.theta, p.arm, p.pool) for p in plain}
    for pick in boosted:
        if pick.job.key in before:
            theta, arm, pool = before[pick.job.key]
            assert (pick.arm, pick.pool) == (arm, pool)
            assert pick.theta == pytest.approx(theta * (1.01 if pick.job.company == "Acme Robotics" else 1))
    assert selection_engine.draw(exploit, explore, {}, "2026-05-10", {}) == plain


def test_the_preference_is_capped(on):
    on["rank_points"] = 1000
    assert company_engine.rank_points({("a", "1"): listed()}) == {("a", "1"): 20}
    on["rank_points"] = 0
    assert company_engine.rank_points({("a", "1"): listed()}) == {}


BOARD = {"jobs": [{"id": 7, "title": "AI Engineer", "location": {"name": "London, UK"}, "absolute_url": "https://x.example/7",
                   "content": "Join us, see acmerobotics.example", "updated_at": "2026-05-09T00:00:00Z"}]}  # fmt: skip


def web(seen, pages):
    def handler(request):
        url = f"{request.url.host}{request.url.path}"
        seen.append(url)
        answer = pages.get(url, 404)
        if isinstance(answer, int):
            return httpx.Response(answer)
        if isinstance(answer, str):
            return httpx.Response(200, text=answer)
        return httpx.Response(200, json=answer)

    return httpx.MockTransport(handler)


def discover_boards(pages, when=NOW):
    seen = []
    found = http.run(lambda gw: whiteboards.fetch(gw, when), transport=web(seen, pages))
    return found, seen


def test_discovery_is_off_until_it_is_turned_on(on, data_dir):
    record_list()
    assert discover_boards({}) == ([], [])


def test_discovery_takes_only_boards_shown_to_be_the_companys(on, data_dir):
    on["discover"] = True
    record_list()
    greenhouse = "boards-api.greenhouse.io/v1/boards"
    pages = {
        f"{greenhouse}/brightwell/jobs": BOARD,  # the list links to it
        "acmerobotics.example/careers": '<script src="//boards.greenhouse.io/embed/job_board/js?for=acmehq"></script>',
        f"{greenhouse}/acmehq/jobs": BOARD,  # the careers page links to it
        f"{greenhouse}/able/jobs": {"jobs": [{**BOARD["jobs"][0], "content": "another Able, at notable.example"}]},
    }
    found, seen = discover_boards(pages)
    assert sorted((p.company, p.ext_id) for p in found) == [("Acme Robotics", "acmehq:7"), ("Brightwell", "brightwell:7")]
    assert not any("cobalt" in url or "zephyrine" in url for url in seen)  # neither UK nor remote open to the UK
    cache = company_directory.read_boards()
    assert cache["Able"]["slug"] is None
    assert ("greenhouse", "acmehq") in next(c for c in company_directory.load() if c.name == "Acme Robotics").boards

    found, seen = discover_boards(pages, NOW + timedelta(days=1))  # hits are read again, the miss is remembered
    assert len(found) == 2 and len(seen) == 2
    _, seen = discover_boards(pages, NOW + timedelta(days=40))
    assert "able.example/careers" in seen


def test_a_board_found_by_name_needs_the_companys_website_in_its_adverts(on, data_dir):
    on["discover"] = True
    record_list()
    found, _ = discover_boards({"boards-api.greenhouse.io/v1/boards/acmerobotics/jobs": BOARD})
    assert [p.company for p in found] == ["Acme Robotics"]


def test_a_company_already_in_the_configured_slugs_is_not_read_again(on, data_dir):
    on["discover"] = True
    config.COMPANY_SLUGS.extend(["brightwell", "acmerobotics", "able"])
    record_list()
    assert discover_boards({}) == ([], [])


def test_lookups_are_capped_and_a_network_failure_is_not_a_miss(on, data_dir):
    on["discover"] = True
    on["boards_per_run"] = 1
    record_list()

    def down(request):
        raise httpx.ConnectError("down")

    assert http.run(lambda gw: whiteboards.fetch(gw, NOW), transport=httpx.MockTransport(down)) == []
    assert company_directory.read_boards() == {}


def test_a_known_board_survives_an_outage(on, data_dir):
    on["discover"] = True
    record_list()
    pages = {"boards-api.greenhouse.io/v1/boards/brightwell/jobs": BOARD}
    discover_boards(pages)
    discover_boards({key: 503 for key in pages}, NOW + timedelta(days=1))
    assert company_directory.read_boards()["Brightwell"]["slug"] == "brightwell"


@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "http://localhost/x", "file:///etc/passwd", "https://a.internal/x"])
def test_local_addresses_in_the_list_are_never_fetched(url):
    assert not whiteboards._safe(url)


def test_rebuild_replays_discovered_jobs_offline(on, data_dir, store):
    on["discover"] = True
    record_list()
    found, _ = discover_boards({"boards-api.greenhouse.io/v1/boards/brightwell/jobs": BOARD})
    with http.use_policy(http.Policy(offline=True)):
        ops_manager.replay_silver(store=store)
        assert [(j.company, j.ext_id) for j in store.load_all_jobs()] == [("Brightwell", "brightwell:7")]
        view = query_manager.get("greenhouse:brightwell:7", store=store)
    assert view["interview"]["reported_process"] == "Take home"
    assert view["untrusted_fields"] == ["advert_text", "interview"]


def test_marks_and_the_reported_process_are_shown_and_apply_auto_prefers_listed(on, data_dir, store, monkeypatch):
    record_list()
    mine = posting(source="greenhouse", ext_id="brightwell:1", company="brightwell", title="AI Engineer", apply_type="greenhouse")
    other = posting(source="greenhouse", ext_id="other:2", company="Other", title="GenAI Engineer", apply_type="greenhouse")

    class Postings:
        async def fetch_postings(self, gateway, names, now):
            return postings_access.PostingBatch([other, mine], [])

    class Directory:
        load = staticmethod(company_directory.load)

        @staticmethod
        async def refresh(gateway, now):
            return None

    search_manager.discover(store=store, postings=Postings(), directory=Directory, now=NOW)
    report = (data_dir / "shortlist.md").read_text()
    assert report.index("brightwell ✓") < report.index("| Other |")
    assert "- **Brightwell** (listed for Leeds, UK; Remote): Take home" in report
    assert "not a promise" in report
    monkeypatch.setattr(apply_manager, "_route_name", lambda job: "greenhouse")
    assert [j.company for j in apply_manager.auto_candidates(store)] == ["brightwell", "Other"]
