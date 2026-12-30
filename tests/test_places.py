"""A place abroad that shares its name with a UK place is not UK or local. Real UK places still are."""

import pytest
from conftest import posting

from eft.engines import filtering_engine
from eft.resource_access import company_directory, identity, location_text

ABROAD = (
    "New York",
    "New York City, NY",
    "New South Wales",
    "New England",
    "Birmingham, AL",
    "London, Ontario",
    "London, ON, CA",
    "Manchester, NH",
    "Manchester, New Hampshire",
    "Cambridge, MA 02139",
    "Cambridge, Massachusetts, US",
    "Hybrid - Oxford, MS",
    "York, PA (Hybrid)",
)
HOME = (
    "York",
    "London",
    "London, UK",
    "Greater London",
    "Birmingham, West Midlands",
    "London or New York",
    "London, New York",
    "London, NY",
    "London, DE",
    "Remote, UK / New York",
    "Cambridge, MA or London",
    "Boston, MA; London",
    "UK-based",
    "London, OR Cambridge",
    "London, IN-person",
    "LEEDS, ON SITE",
    "Newcastle, NE",
    "London, Virginia Water",
    "UK, California",
    "Offices: England, TX",
)
ASSESS_HOME = ("North Yorkshire", "UKI")  # assess has always taken these; is_uk matches whole names
NOT_UK_WORDS = ("Milwaukee, WI", "Kyiv, Ukraine")


@pytest.fixture
def york(monkeypatch):
    """The example settings (york is a local place) with birmingham, london and manchester local as well."""
    places = [*filtering_engine.config.SEARCH["ok_locations"], "birmingham", "london", "manchester"]
    monkeypatch.setitem(filtering_engine.config.SEARCH, "ok_locations", places)


@pytest.mark.parametrize("place", ABROAD)
def test_abroad_is_not_uk(place):
    assert not location_text.is_uk(place)


@pytest.mark.parametrize("place", HOME)
def test_home_is_still_uk(place):
    assert location_text.is_uk(place)


@pytest.mark.parametrize("place", (*ABROAD, *NOT_UK_WORDS))
def test_assess_takes_abroad_as_neither_uk_nor_local(york, place):
    # a company board keeps UK places only; an aggregator's city must be local, else its advert is checked
    assert filtering_engine.assess(posting(source="greenhouse", location=place)).status == "filtered:not UK"
    assert filtering_engine.assess(posting(source="linkedin", location=place)).status == "filtered:location"


@pytest.mark.parametrize("place", (*HOME, *ASSESS_HOME))
def test_assess_keeps_home(york, place):
    # York and Newcastle are not among the board filter's UK markers: they pass where a local city does
    source = {"York": "linkedin", "North Yorkshire": "linkedin", "Newcastle, NE": "adzuna"}.get(place, "greenhouse")
    assert filtering_engine.assess(posting(source=source, location=place)).status == "shortlist"


def test_a_board_job_open_to_europe_or_the_uk_still_passes():
    for place in ("Remote, EMEA", "Remote - Europe", "Remote, UK / New York"):
        assert filtering_engine.assess(posting(source="greenhouse", location=place)).status == "shortlist"


def test_an_abroad_job_does_not_share_a_uk_job_location(york):
    assert identity.location_bucket("London, Ontario").startswith("other:")
    assert identity.location_bucket("Milwaukee, WI").startswith("other:")
    for place in ("London, UK", "London or New York", "Remote, New York", "Remote-Friendly, CA", "", None):
        assert identity.location_bucket(place) == "uk"


def test_the_company_list_reads_places_the_same_way():
    assert company_directory._where("Cambridge, MA; New York, NY") == (False, False)
    assert company_directory._where("San Francisco, CA, London") == (True, False)
    assert company_directory._where("London / New York") == (True, False)
