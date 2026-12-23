"""
Thurrock prints a list of streets, each with its day and its round, A or B: one round's blue and brown bins go
the week the other's green or grey one does, and food goes every week. The library works the street out from a
map and takes the nearest name, which can be the wrong road, so this only takes the council's own exact name.
Its days are the usual ones; the Christmas changes come from the council's page (data/christmas/t.json).
"""
import re
from datetime import date, timedelta

import httpx
from bs4 import BeautifulSoup

from app.adapters.base import AdapterError, LookupInput, MissingInput, RawCollection

PAGE = "https://www.thurrock.gov.uk/household-bin-collection-days/street-names"
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
# The council's page: 14 to 18 December 2026 is blue and brown for round A, green or grey for round B.
# It was A's week on 17 November 2025 as well, so the turns carry on through Christmas.
A_BLUE_WEEK = date(2026, 12, 14)
AHEAD = 10  # weeks


def _words(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", (text or "").upper().replace("'", "").replace("’", "")).strip()


def streets(html: str) -> list[tuple[str, str, str, str]]:
    """(street, town, day, round), "Nare Road, Aveley" being a street and its town."""
    out = []
    for tr in BeautifulSoup(html, "html.parser").find_all("tr"):
        cells = [td.get_text(" ", strip=True).replace("\xa0", " ") for td in tr.find_all("td")]
        if len(cells) == 3 and cells[1] in DAYS and cells[2] in ("A", "B"):
            street, _, town = cells[0].rpartition(",")
            out.append((street, town, cells[1], cells[2]))
    return out


def pick(listed: list[tuple[str, str, str, str]], street: str, line: str) -> tuple[str, str] | None:
    """Its day and round. A road listed in parts ("1-29 only"), or in two towns, counts only when the address
    says which town, or when every part has the same days."""
    same = [s for s in listed if _words(re.sub(r"\(.*?\)", "", s[0])) == _words(street)]
    here = [s for s in same if f" {_words(s[1])} " in f" {_words(line)} "] or same
    days = {(s[2], s[3]) for s in here}
    return days.pop() if len(days) == 1 else None


def dates(day: str, round_: str, today: date) -> list[RawCollection]:
    out = []
    monday = today - timedelta(days=today.weekday())
    for week in (monday + timedelta(weeks=i) for i in range(AHEAD)):
        on = week + timedelta(days=DAYS.index(day))
        a_blue = (week - A_BLUE_WEEK).days // 7 % 2 == 0
        bins = ["Blue Bin", "Brown Bin"] if a_blue == (round_ == "A") else ["Green/Grey Bin"]
        out += [RawCollection(b, on) for b in [*bins, "Food Bin"]]
    return out


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None, today: date | None = None) -> list[RawCollection]:
    from app.adapters.overrides import street_parts

    if not lookup.address_line:
        raise MissingInput("the street")
    if re.match(r"\s*(flat|apartment)\b", lookup.address_line, re.IGNORECASE):
        raise AdapterError("thurrock.gov.uk: its list is for houses, not flats", retryable=False)
    http = client or httpx.Client(headers={"User-Agent": "Binjamin/1.0 (+https://binjamin.uk)"}, timeout=20,
                                  follow_redirects=True)
    try:
        for street in street_parts(lookup.address_line):
            letter = street[0].lower()
            r = http.get(PAGE if letter == "a" else f"{PAGE}-{letter}")
            if r.status_code == 404:  # no streets with that letter
                continue
            r.raise_for_status()
            listed = streets(r.text)
            if not listed:
                raise AdapterError("thurrock.gov.uk: its list of streets has changed")
            if found := pick(listed, street, lookup.address_line):
                return dates(*found, today or date.today())
    except httpx.HTTPError as e:
        raise AdapterError(f"thurrock.gov.uk: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    raise AdapterError("thurrock.gov.uk: that street isn't in its list, or has more than one day", retryable=False)
