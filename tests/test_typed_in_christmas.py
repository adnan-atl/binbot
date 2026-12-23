"""Where people type their bins in, only our table knows what Christmas does to them. On 22 Dec 2026
someone in Rutland typed Wednesdays and was told their bin was due "tomorrow": Rutland had moved it
to that same day."""
from datetime import date

import pytest

from app.adapters.base import RawCollection
from app.adapters.manual import MAX_MOVE_DAYS, clean_moves, expand_rule
from app.adapters.registry import BLOCKED
from app.services import holidays
from app.services.holidays import council_moves, lookup_moves

COUNCILS = holidays._table()
# Their pages have crews out on New Year's Day
NEW_YEARS_DAY = {"Cornwall", "Dover", "Folkestone and Hythe", "Birmingham", "Gwynedd"}
KINDS = ("general", "recycling", "food", "garden", "paper", "glass", "other")


def _dates(gss, kind, day, frequency="weekly", anchor=None, start=date(2026, 12, 22), days=22):
    rule = {"days": [day], "frequency": frequency, "anchor": anchor, "moves": council_moves(gss, kind)}
    return [d.isoformat()[5:] for d in expand_rule(rule, start, days)]


def test_rutland_wednesdays():
    assert _dates("E06000017", "general", "WED", "fortnightly", "2026-12-21") == ["12-22", "01-07"]
    assert _dates("E06000017", "recycling", "WED", "fortnightly", "2026-12-28") == ["12-31", "01-13"]
    assert _dates("E06000017", "garden", "WED") == ["01-13"]


def test_trafford_moves_christmas_day_by_bin():
    assert _dates("E08000009", "general", "FRI") == ["12-29", "01-03", "01-08"]
    assert _dates("E08000009", "recycling", "FRI") == ["12-30", "01-03", "01-08"]
    assert _dates("E08000009", "food", "FRI") == ["12-28", "01-08"]  # none 28 Dec to 3 Jan
    assert _dates("E08000009", "food", "MON") == ["01-04", "01-11"]


def test_days_with_no_collection_at_all():
    assert _dates("E07000102", "general", "FRI") == ["12-24", "01-08"]  # Three Rivers
    assert _dates("E08000026", "food", "FRI") == ["01-02", "01-08"]  # Coventry
    assert _dates("S12000050", "recycling", "FRI") == ["01-08"]  # North Lanarkshire: which one, we can't tell


def test_councils_that_run_late_into_january():
    assert _dates("E07000148", "general", "MON", days=28) == ["12-30", "01-06", "01-12", "01-18"]  # Norwich
    assert _dates("E07000211", "general", "THU") == ["12-24", "01-02", "01-08"]  # Reigate and Banstead


def test_scottish_borders_lookup_still_shows_new_years_day():
    general = [RawCollection("General waste", d) for d in (date(2027, 1, 1), date(2027, 1, 15))]
    assert [i.date for i in lookup_moves("S12000026", general)] == [date(2027, 1, 3), date(2027, 1, 15)]


@pytest.mark.parametrize("gss", sorted(COUNCILS))
def test_every_table_is_sound(gss):
    for kind in KINDS:
        moves = council_moves(gss, kind)
        assert clean_moves(moves) == moves, "a resident saving the form would lose some"
        for usual, new in moves.items():
            assert date(2026, 12, 14) <= date.fromisoformat(usual) <= date(2027, 3, 31)
            if new is not None:
                assert new != usual and new != "2026-12-25"
                assert new != "2027-01-01" or COUNCILS[gss]["council"] in NEW_YEARS_DAY
                assert abs((date.fromisoformat(new) - date.fromisoformat(usual)).days) <= MAX_MOVE_DAYS


def test_which_typed_in_councils_still_have_no_table():
    # Halton, Canterbury and East Lindsey: nothing we could confirm on 22 Dec. (Walsall's site checks
    # browsers too, on the branch that's waiting for January.)
    assert set(BLOCKED) - set(COUNCILS) <= {"E06000006", "E07000106", "E07000137", "E08000030"}


def test_wiltshire_garden_waste_stops_for_christmas():
    # Somebody typed Fridays from 25 Dec 2026 and was booked for Christmas Day
    assert _dates("E06000054", "garden", "FRI", "fortnightly", "2026-12-21", days=32) == ["01-08", "01-22"]
    assert _dates("E06000054", "garden", "WED", "fortnightly", "2026-12-21", days=32) == ["12-23", "01-20"]
    assert _dates("E06000054", "general", "WED", days=16) == ["12-23", "12-30", "01-06"]
