"""Utility: reading a place name that a UK place shares with somewhere else ("New York", "London, Ontario"). Pure: no I/O.

When the text could mean either, it is left as it is: a missed UK job is worse than an extra one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# US states and Canadian provinces, as written after a town. Left out because they also follow a UK town in a list of
# places: DC, DE, LA, NE, NL, NY, "New York", "Washington" and "Georgia".
CODES = "AL|AK|AZ|AR|CA|CO|CT|FL|ID|IL|IA|KS|KY|MD|MA|MI|MN|MS|MO|MT|NV|NH|NJ|NM|NC|ND|PA|RI|SC|SD|TN|TX|UT|VT|VA|WV|WI|WY"
CANADA = "AB|BC|MB|NB|NS|NT|NU|PE|QC|SK|YT"
# Codes that are also words ("London, OR Cambridge") and full names ("London, Virginia Water") must end the place.
WORD_CODES = "GA|HI|IN|ME|OH|OK|ON|OR|WA"
NAMES = (
    "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|hawaii|idaho|illinois|indiana|iowa|"
    "kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|"
    "nevada|new hampshire|new jersey|new mexico|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|"
    "rhode island|south carolina|south dakota|tennessee|texas|utah|vermont|virginia|west virginia|wisconsin|wyoming|"
    "alberta|british columbia|manitoba|new brunswick|newfoundland|nova scotia|ontario|quebec|saskatchewan"
)
ENDS = r"(?=\s*(?:$|[^\w\s]|\d{5}|(?i:or|and|area|remote|hybrid|usa?|canada|united states)\b))"
# one word of a town's name: not a country of the UK, a word that joins two places or one that says how the work is done
WORD = r"(?!(?i:or|and|in|uk|gb|england|scotland)(?![\w-])|(?i:remote|hybrid)(?!\w))[\w.'’]+"
TOWN_ABROAD = re.compile(
    rf"(?<![\w.'’-]){WORD}(?:[ -]{WORD})*,\s*(?:(?:{CODES}|{CANADA})(?![\w-])|(?:{WORD_CODES}|(?i:{NAMES}))(?!-\w){ENDS})"
)
NAMESAKE = re.compile(r"\bnew (?:york|england|south wales|hampshire)\b", re.I)
UK_WORD = re.compile(r"(?<![a-z])uk(?:i|ie)?(?![a-z])")  # "uk" inside "milwaukee" or "ukraine" is not the UK


def without_abroad(text: str) -> str:
    """The text with the places that are plainly somewhere else taken out, so their names do not read as UK ones."""
    return NAMESAKE.sub(" ", TOWN_ABROAD.sub(" ", text or ""))


def names(text: str, places: Iterable[str]) -> bool:
    """Whether the text names one of the (lower-case) places here: as part of a word too, except "uk"."""
    home = without_abroad(text).lower()
    return any(UK_WORD.search(home) if place == "uk" else place in home for place in places)
