"""Buckinghamshire residents type their bins in (its form needs a reCAPTCHA), so the council's
Christmas changes have to come from our table. From its own page, 22 Dec 2026."""
from app.services.holidays import council_moves


def test_friday_round_moves_and_garden_is_paused():
    moves = council_moves("E06000060", "recycling")
    assert [moves[d] for d in ("2026-12-25", "2027-01-01", "2027-01-08", "2027-01-15")] == [
        "2026-12-29", "2027-01-05", "2027-01-11", "2027-01-16"]
    garden = council_moves("E06000060", "garden")
    assert garden["2027-01-22"] is None and "2027-01-25" not in garden
