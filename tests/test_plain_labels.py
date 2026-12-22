"""Bins are named the way people say them, not the way the crews' job list does."""
import pytest

from app.services.normalize import bin_tag


@pytest.mark.parametrize("label, category, shown", [
    ("Empty Standard Mixed Recycling", "recycling", "Mixed Recycling"),
    ("Empty Standard General Waste", "general", "General waste"),
    ("Empty 180L Blue", "recycling", "Blue bin"),
    ("Collect Domestic Refuse", "general", "General waste"),
    ("Collect Domestic Paid Garden", "garden", "Garden waste"),
    ("240 RECYCLING", "recycling", "Recycling"),
    ("BLACK RUBBISH WHEELIE BIN", "general", "Black rubbish wheelie bin"),
    ("1 x ES_Refuse 1100", "general", "General waste"),
    ("Domestic Recycling Waste Collection Service", "recycling", "Recycling"),
    ("Green Garden Waste Collection Service", "garden", "Green Garden Waste"),
    ("Christmas tree collection", "garden", "Christmas tree collection"),
    ("Recycling (green bin) and glass box(es)", "recycling", "Recycling (green bin) and glass box(es)"),
    ("Mixed dry recycling (blue lidded bin)", "recycling", "Blue lidded bin (Mixed dry recycling)"),
    ("Blue Bin", "recycling", "Blue Bin"), ("DMR", "recycling", "DMR"),
])
def test_shown_as(label, category, shown):
    assert bin_tag({"label": label, "category": category, "colour": None}).split(" ", 1)[1] == shown
