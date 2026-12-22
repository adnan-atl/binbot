"""Enfield checks browsers, so residents type their bins in and our table moves their Christmas
days. The reader took ~50s, could pick the wrong home and lost January dates (22 Dec 2026)."""
from app.adapters.registry import BLOCKED
from app.services.holidays import council_moves


def test_enfield_is_typed_in_with_its_christmas_changes():
    assert "E09000010" in BLOCKED
    moves = council_moves("E09000010", "general")
    assert moves["2026-12-25"] == "2026-12-28" and moves["2026-12-30"] == "2026-12-31"
    assert moves["2026-12-31"] == "2027-01-02" and moves["2027-01-08"] == "2027-01-09"
