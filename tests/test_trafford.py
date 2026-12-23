"""Trafford: the council says which printed calendar a home is on, and we know what's on it (adapters/trafford.py)."""
import json
from datetime import date

import httpx
import pytest

from app.adapters import trafford
from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress
from app.adapters.registry import candidates
from app.services import holidays

HOMES = {"100010000001": "1 Mill Lane, Sale, M99 9ZZ", "100010000011": "11 Mill Lane, Sale, M99 9ZZ",
         "100010000012": "11A Mill Lane, Sale, M99 9ZZ"}

# Read off the council's calendars on 23 Dec 2026: the shapes are blue +, grey o, black ^
PRINTED = {
    "MON-A": "+2026-11-02 o2026-11-23 +2026-11-30 ^2026-12-14 +2026-12-28 o2027-01-04 ^2027-04-05 ^2027-05-31 o2027-08-30 +2027-09-06 +2027-11-29",
    "MON-B": "o2026-11-02 ^2026-11-09 +2026-11-23 ^2026-12-07 o2026-12-28 ^2027-01-04 ^2027-03-29 +2027-08-30 +2027-09-27 o2027-11-29",
    "TUE-A": "+2026-11-03 ^2026-12-15 o2026-12-22 +2026-12-29 ^2027-01-12 +2027-01-26 ^2027-06-29 o2027-08-31 +2027-11-30",
    "TUE-B": "o2026-11-03 ^2026-11-10 +2026-12-22 o2026-12-29 ^2027-01-05 ^2027-03-30 o2027-06-29 +2027-08-31 o2027-11-30",
    "WED-A": "+2026-11-04 o2026-12-23 +2026-12-30 ^2027-01-13 o2027-03-31 ^2027-06-30 o2027-09-29 ^2027-11-17",
    "WED-B": "o2026-11-04 +2026-12-23 o2026-12-30 ^2027-01-06 ^2027-03-31 o2027-06-30 +2027-09-29 +2027-11-24",
    "THU-A": "+2026-11-05 o2026-12-24 +2026-12-31 ^2027-01-14 o2027-04-29 ^2027-07-29 o2027-09-30 ^2027-11-18",
    "THU-B": "o2026-11-05 +2026-12-24 o2026-12-31 ^2027-01-07 ^2027-04-29 o2027-07-29 +2027-09-30 +2027-11-25",
    "FRI-A": "+2026-11-06 ^2026-12-18 o2027-01-08 ^2027-01-15 +2027-01-29 o2027-04-30 ^2027-07-30 o2027-10-29 o2027-11-26",
    "FRI-B": "o2026-11-06 ^2026-12-11 ^2027-01-08 +2027-01-22 ^2027-04-30 o2027-07-30 +2027-10-29 +2027-11-26",
}
BINS = {"+": trafford.BLUE, "o": trafford.GREY, "^": trafford.BLACK}


@pytest.mark.parametrize("name", PRINTED)
def test_the_days_on_the_printed_calendars(name):
    days = {c.date: c.label for c in trafford.collections(*name.split("-")) if c.label != trafford.GREEN}
    for said in PRINTED[name].split():
        assert days[date.fromisoformat(said[1:])] == BINS[said[0]], said
    assert max(days) <= trafford.ENDS


def _page(rows):
    """Their page: the homes are in its script, as JSON inside a string."""
    return f"<script>const collectionData = JSON.parse({json.dumps(json.dumps(rows)) if rows else "'[]'"});</script>"


def _home(uprn, link="OTP Bin Calendar 2026-27 FRI-A.pdf", day="Friday"):
    return {"Id": uprn, "Address": HOMES[uprn], "Collections": [{
        "Description": "Your collection day is:", "CollectionDay": day, "ExtraInformation": None,
        "CalendarLink": link and f"https://example.gov.uk/2026-10/{link}"}]}


def _run(rows=None, page=None, **lookup):
    answer = page or _page([_home(u) for u in HOMES] if rows is None else rows)
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=answer)))
    return trafford.fetch(LookupInput(postcode="M99 9ZZ", **lookup), client=client)


@pytest.mark.parametrize("lookup, home", [
    ({"uprn": "100010000012"}, "100010000012"), ({"uprn": "0100010000012"}, "100010000012"), ({"house_number": "1"}, "100010000001"),
    ({"uprn": "9", "house_number": "11"}, "100010000011"), ({"house_number": "11a"}, "100010000012")])
def test_picks_the_home_itself(lookup, home):
    rows = [_home(u, *(() if u == home else ("OTP Bin Calendar 2026-27 MON-B.pdf", "Monday"))) for u in HOMES]
    assert {c.date.strftime("%a") for c in _run(rows, **lookup)} == {"Fri"}


def test_christmas_is_what_their_page_and_their_own_calendar_say():
    """FRI-A, as printed: green on Mon 28 Dec, grey on Tue 29, blue on Sun 3 Jan, then Fridays again."""
    got = holidays.lookup_moves("E08000009", _run(uprn="100010000001"))
    said = sorted((c.date.isoformat(), c.label.split()[0]) for c in got if date(2026, 12, 19) <= c.date <= date(2027, 1, 15))
    assert said == [("2026-12-28", "Green"), ("2026-12-29", "Grey"), ("2027-01-03", "Blue"), ("2027-01-08", "Green"),
                    ("2027-01-08", "Grey"), ("2027-01-15", "Black"), ("2027-01-15", "Green")]


@pytest.mark.parametrize("rows, house", [(None, "99"), (None, None), ([], "1")])
def test_a_home_that_isnt_on_their_list(rows, house):
    with pytest.raises(AdapterError, match="not in Trafford's list"):
        _run(rows, house_number=house)


@pytest.mark.parametrize("link, day", [("OTP Bin Calendar 2027-28 FRI-A.pdf", "Friday"), ("Communal bins.pdf", "Friday"),
                                       ("OTP Bin Calendar 2026-27 FRI-A.pdf", "Monday")])
def test_a_calendar_we_havent_read(link, day):  # next year's needs somebody to read it
    with pytest.raises(AdapterError, match="a calendar we haven't read"):
        _run([_home("100010000001", link, day)], house_number="1")


def test_no_calendar_and_a_page_that_has_changed():
    with pytest.raises(NoCollectionsForAddress):
        _run([_home("100010000001", None)], house_number="1")
    for page in ("<p>We've moved</p>", "<script>const collectionData = JSON.parse(everything);</script>"):
        with pytest.raises(AdapterError, match="has changed"):
            _run(page=page, house_number="1")


def test_people_there_are_looked_up():
    assert [s.module for s in candidates("E08000009", "Trafford")] == ["BinBotTrafford"]
