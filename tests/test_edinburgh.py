"""Edinburgh: the council's own calendar for each home (adapters/edinburgh.py)."""
import json
from datetime import date

import httpx
import pytest

from app.adapters import edinburgh
from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

HOMES = [("906000000001.0", "1 MILL BRAE"), ("906000000014.0", "14 MILL BRAE"), ("906000000141.0", "14/3 MILL BRAE"),
         ("906000000142.0", "14A MILL BRAE"), ("906000000016.0", "16/1 MILL BRAE"), ("906000000017.0", "16/2 MILL BRAE")]


def _job(subject, day, status="Not Started", kind="Job"):
    return {"Subject": subject, "StartTimeFormatted": day, "Status": status, "AppointmentType": kind,
            "Icon": "<svg class=\"x\"]),</svg>"}  # their icons are in there, brackets and all


JOBS = [_job("140L Residual", "11/12/2026", "Closed-Complete"), _job("140L Residual", "27/12/2026"), _job("Food waste", "28/12/2026"),
        _job("Food waste", "28/12/2026"), _job("240L Recycling", "03/01/2027"), _job("Glass", "03/01/2027"),
        _job("Garden Waste", "13/01/2027"), _job("Glass", "15/01/2027", "Cancelled"), _job("Closed for the day", "01/01/2027", kind="Notice")]


def _script(name, rows):
    return f'new ejs.{name}({{"dataSource": ejs.data.DataUtil.parse.isJson({json.dumps(rows, indent=2)}), "zIndex": 1000.0}})'


def _run(jobs=JOBS, page="<form><input name='__RequestVerificationToken' value='{}'></form>", **lookup):
    asked = []

    def council(req):
        form = dict(httpx.QueryParams(req.content.decode())) if req.method == "POST" else {}
        asked.append((req.url.params.get("handler"), form))
        out = page.format(len(asked))
        if len(asked) > 1:
            out += _script("dropdowns.DropDownList", [{"UPRN": float(u), "Premises": f"{a}, EDINBURGH, EH99 9ZZ"} for u, a in HOMES])
        if len(asked) > 2:
            out += _script("schedule.Schedule", jobs)
        return httpx.Response(200, text=out)

    got = edinburgh.fetch(LookupInput(postcode="EH99 9ZZ", **lookup), client=httpx.Client(transport=httpx.MockTransport(council)))
    return got, asked


def test_what_is_booked_for_the_home():
    got, asked = _run(uprn="906000000014")
    assert got == [RawCollection("General waste", date(2026, 12, 11)), RawCollection("General waste", date(2026, 12, 27)),
                   RawCollection("Food waste", date(2026, 12, 28)), RawCollection("Recycling", date(2027, 1, 3)),
                   RawCollection("Glass", date(2027, 1, 3)), RawCollection("Garden waste", date(2027, 1, 13))]
    assert [h for h, _ in asked] == [None, "SearchPostcode", "SelectPrem"]
    assert [f.get("__RequestVerificationToken") for _, f in asked] == [None, "1", "2"]  # each page's own goes back with the next


@pytest.mark.parametrize("lookup, home", [
    ({"uprn": "906000000141"}, "906000000141"), ({"house_number": "14"}, "906000000014"),
    ({"uprn": "999", "house_number": "14/3"}, "906000000141"), ({"house_number": "1"}, "906000000001")])
def test_picks_the_home_itself(lookup, home):
    assert _run(**lookup)[1][-1][1]["SelectedPremises"] == home


@pytest.mark.parametrize("house", ["16", "99", None])
def test_a_flat_without_its_number_is_nobodys(house):
    with pytest.raises(AdapterError, match="not in Edinburgh's list"):
        _run(house_number=house)


def test_nothing_booked_and_a_page_that_has_changed():
    with pytest.raises(NoCollectionsForAddress):
        _run([], uprn="906000000014")
    with pytest.raises(AdapterError, match="has changed"):
        _run(page="<p>We've moved</p>", uprn="906000000014")
