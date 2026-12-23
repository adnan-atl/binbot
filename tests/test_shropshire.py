"""Shropshire: the council's new site (adapters/shropshire.py)."""
import json
from datetime import date

import httpx
import pytest

from app.adapters import shropshire
from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection
from app.adapters.registry import candidates
from app.adapters.ukbcd import UKBCDAdapter

HOMES = [{"id": "11", "name": "1 MILL LANE, LUDLOW, SY8 9ZZ", "uprn": "100070000001"},
         {"id": "12", "name": "10 MILL LANE, LUDLOW, SY8 9ZZ", "uprn": "100070000010"},
         {"id": "13", "name": "FLAT 1, 12 MILL LANE, LUDLOW, SY8 9ZZ", "uprn": "100070000012"},
         {"id": "14", "name": "1A MILL LANE, LUDLOW, SY8 9ZZ", "uprn": "100070000013"}]


def _bin(name, *days):
    return {"serviceName": name, "serviceSchedules": [
        {"originalScheduledDate": usual and f"{usual}T00:00:00", "currentScheduledDate": now and f"{now}T00:00:00",
         "completedDate": done and f"{done}T09:00:00"} for usual, now, done in days]}


BINS = {"activeServices": [
    _bin("Recycling Collection", ("2026-12-11", "2026-12-11", "2026-12-11"), ("2026-12-25", "2026-12-24", None)),
    _bin("General Waste Collection", ("2027-01-01", "2027-01-02", None)),
    _bin("Garden Waste Collection", ("2027-01-08", None, None)),
    _bin("Deliver Black Bags", ("2027-04-05", "2027-04-05", None))]}


def _run(homes=HOMES, bins=BINS, **lookup):
    asked = []

    def council(req):
        body = json.loads(req.content)
        asked.append(body)
        return httpx.Response(200, json={"data": homes} if req.url.path.endswith("getPropertySearch") else bins)

    got = shropshire.fetch(LookupInput(postcode="SY8 9ZZ", **lookup),
                           client=httpx.Client(transport=httpx.MockTransport(council)))
    return got, asked


def test_reads_the_day_it_moved_to_and_leaves_out_what_has_been_and_deliveries():
    got, asked = _run(uprn="100070000010")
    assert got == [RawCollection("Recycling Collection", date(2026, 12, 24)),
                   RawCollection("General Waste Collection", date(2027, 1, 2)),
                   RawCollection("Garden Waste Collection", date(2027, 1, 8))]
    assert asked[0] == {"councilId": "32", "searchQuery": "SY8 9ZZ"} and asked[1]["pointId"] == "12"


@pytest.mark.parametrize("lookup, home", [
    ({"uprn": "100070000010", "house_number": "1"}, "12"), ({"uprn": "999", "house_number": "1"}, "11"),
    ({"house_number": "Flat 1"}, "13"), ({"house_number": "1a"}, "14")])
def test_picks_the_home_not_the_first_one_with_that_number_in_it(lookup, home):
    assert _run(**lookup)[1][-1]["pointId"] == home


def test_what_it_cant_find():
    with pytest.raises(AdapterError, match="not in Shropshire's list"):
        _run(house_number="12")
    with pytest.raises(NoCollectionsForAddress):
        _run(homes=[], house_number="1")
    with pytest.raises(NoCollectionsForAddress):
        _run(bins={"activeServices": []}, house_number="1")


@pytest.mark.parametrize("change", [{"homes": None}, {"homes": "sorry"}, {"bins": {}}, {"bins": []}])
def test_a_changed_site_is_a_broken_lookup_not_a_home_without_bins(change):
    """What went wrong in December: the site changed and only a resident noticed."""
    if change.get("homes", HOMES) is None:
        got = pytest.raises(AdapterError)
    else:
        got = pytest.raises(AdapterError, match="its answer has changed")
    with got as e:
        _run(**change, uprn="100070000001")
    assert change.get("homes", HOMES) is None or not isinstance(e.value, NoCollectionsForAddress)


def test_goes_before_the_librarys():
    specs = candidates("E06000051", "Shropshire")
    assert [s.module for s in specs[:2]] == ["BinBotShropshire", "ShropshireCouncil"]
    UKBCDAdapter(specs[0]).validate(LookupInput(postcode="SY8 9ZZ", house_number="1"))  # a number alone will do
