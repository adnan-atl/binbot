"""Two councils from the 22 Dec 2026 rush: West Berkshire started checking browsers, and East
Hampshire's calendar doesn't name the bins it moved for Christmas."""
from datetime import date

from app.adapters.base import RawCollection
from app.adapters.overrides import OVERRIDES, east_hampshire_names
from app.adapters.registry import BLOCKED, load_specs
from app.services.holidays import council_moves

RUBBISH, RECYCLING = "Rubbish (black bin)", "Recycling (green bin) and glass box(es)"
MOVED = "Collection (bank holiday change)"


def test_west_berkshire_is_typed_in_with_its_christmas_changes():
    assert "E06000037" in BLOCKED
    moves = council_moves("E06000037", "general")
    assert moves["2026-12-28"] == "2026-12-30" and moves["2027-01-15"] == "2027-01-16"
    garden = council_moves("E06000037", "garden")
    assert garden["2026-12-25"] == "2026-12-29" and garden["2027-01-04"] is None
    assert garden["2027-01-11"] == "2027-01-12"


def test_east_hampshire_moved_collections_get_their_bin():
    items = [RawCollection(MOVED, date(2026, 12, 29)), RawCollection(MOVED, date(2027, 1, 5)),
             RawCollection(RUBBISH, date(2027, 1, 11)), RawCollection(RECYCLING, date(2027, 1, 18)),
             RawCollection(RUBBISH, date(2027, 1, 25)), RawCollection(RECYCLING, date(2027, 2, 1))]
    got = {c.date: c.label for c in east_hampshire_names(items)}
    assert got[date(2026, 12, 29)] == RUBBISH and got[date(2027, 1, 5)] == RECYCLING
    assert load_specs()["E07000085"].module in OVERRIDES


def test_east_hampshire_never_guesses():
    lone = [RawCollection(MOVED, date(2026, 12, 29)), RawCollection(MOVED, date(2027, 5, 4))]
    assert {c.label for c in east_hampshire_names(lone)} == {MOVED}
