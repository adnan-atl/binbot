"""Brighton & Hove: our own run of the council's form (overrides.brighton_and_hove)."""
import pytest

from app.adapters.base import NoCollectionsForAddress
from app.adapters.overrides import bh_parse, bh_pick

OPTS = ["Select...", "1 Friar Road, Brighton, BN1 6NG", "2 Friar Road, Brighton, BN1 6NG",
        "6 Friar Road, Brighton, BN1 6NG", "16 Friar Road, Brighton, BN1 6NG",
        "Flat 2, 14 Friar Road, Brighton, BN1 6NG"]


def test_picks_the_house_not_the_postcode():
    """The library picked the first option containing "6": every one does (BN1 6NG)."""
    assert bh_pick(OPTS, "6", None) == 3
    assert bh_pick(OPTS, "1", None) == 1  # not 16
    assert bh_pick(OPTS, "Flat 2, 14", None) == 5
    assert bh_pick(OPTS, "99", None) is None


def test_whole_address_wins():
    assert bh_pick(OPTS, "6", "16, FRIAR ROAD, BRIGHTON, BN1 6NG") == 4


def test_parses_the_list():
    text = ("Collection type Recycling Collection day Monday Due date 30 November 2026 Status "
            "Your collection has not been made yet.\nCollection type Refuse\nCollection day "
            "Tuesday\nDue date 01 December 2026 Status Your collection has not been made yet.")
    got = [(i.label, i.date.isoformat()) for i in bh_parse(text)]
    assert got == [("Recycling", "2026-11-30"), ("Refuse", "2026-12-01")]
    with pytest.raises(NoCollectionsForAddress):
        bh_parse("Next collections Can't find your address?")
