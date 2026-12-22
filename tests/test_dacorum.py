"""Dacorum: our own run of the council's form (adapters/dacorum.py)."""
from datetime import date

import httpx
import pytest

from app.adapters import dacorum
from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

HOMES = ["1 Mill Lane Tring HP23 9ZZ ;100080000001", "10 Mill Lane Tring HP23 9ZZ ;100080000010",
         "11 Mill Lane Tring HP23 9ZZ ;100080000011", "Flat 1 11 Mill Lane Tring HP23 9ZZ ;100080000012"]
STATE = '<input type="hidden" name="__VIEWSTATE" value="{}"/>'


def _bin(name, day):
    return (f'<div style=" margin:5px;"><div style="display:inline-block;"><strong>{name}</strong></div>'
            '<div style="display:table;"><div style="display:table-row;"><div style="display:table-cell;">Next collection on: </div>'
            f'<div style="display:table-cell;">{day}</div></div></div></div><hr/>')


SCHEDULE = ('<div id="MainContent_updPnl"><span>Your usual collection day is <strong>Friday</strong></span>'
            + _bin("Blue bin and kerbside caddy", "Thu, 24 Dec 2026") + _bin("Grey bin and kerbside caddy", "Mon, 04 Jan 2027") * 2
            + "<p><strong>Please note: We may collect your waste on a different day over bank holidays.</strong></p></div>")
NOTHING = ('<div id="MainContent_updPnl"><div><strong>No schedule available for 11 Mill Lane.<br/>Please note, if you live in a '
           "flat or on a High Street this service is not yet available to you.</strong></div></div>")


def _run(answer=SCHEDULE, **lookup):
    asked = []

    def council(req):
        form = dict(httpx.QueryParams(req.content.decode())) if req.method == "POST" else {}
        asked.append(form)
        if not form:
            return httpx.Response(200, text=f"<form>{STATE.format('a')}</form>")
        if "ctl00$MainContent$btnFindAddr" in form:
            options = "".join(f'<option value="{h}">{h.split(" ;")[0]}</option>' for h in HOMES)
            return httpx.Response(200, text=f'<form>{STATE.format("b")}<select id="lstBxAddrList">{options}</select></form>')
        return httpx.Response(200, text=f"<form>{answer}</form>")

    got = dacorum.fetch(LookupInput(postcode="HP23 9ZZ", **lookup), client=httpx.Client(transport=httpx.MockTransport(council)))
    return got, asked


def test_reads_each_bin_once():
    got, asked = _run(uprn="100080000011")
    assert got == [RawCollection("Blue bin and kerbside caddy", date(2026, 12, 24)),
                   RawCollection("Grey bin and kerbside caddy", date(2027, 1, 4))]
    assert [f.get("__VIEWSTATE") for f in asked] == [None, "a", "b"]  # each answer's state goes back with the next


@pytest.mark.parametrize("lookup, home", [
    ({"uprn": "100080000010"}, HOMES[1]), ({"uprn": "999", "house_number": "1"}, HOMES[0]),
    ({"house_number": "Flat 1"}, HOMES[3]), ({"house_number": "11"}, HOMES[2])])
def test_picks_the_home_not_the_first_one_with_that_number_in_it(lookup, home):
    assert _run(**lookup)[1][-1]["ctl00$MainContent$lstBxAddrList"] == home


def test_an_address_it_doesnt_know_and_one_with_no_schedule():
    with pytest.raises(AdapterError, match="not in Dacorum's list"):
        _run(house_number="99")
    with pytest.raises(NoCollectionsForAddress):
        _run(NOTHING, uprn="100080000011")
