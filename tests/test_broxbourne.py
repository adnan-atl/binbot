"""Broxbourne without a browser (adapters/broxbourne.py), and its "Domestic" bin."""
from datetime import date
from urllib.parse import parse_qs

import httpx
import pytest

from app.adapters import broxbourne
from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection
from app.adapters.registry import candidates
from app.models import BinCategory
from app.services.normalize import categorise

Q = "qabc"
HELD = ('<form action="/site-search/results/"><input name="q"></form><form action="/xfp/form/205" method="post">'
        '<input type="hidden" name="__token" value="T{n}"><input type="hidden" name="page" value="490">'
        f'<input name="{Q}_0_0" value="" autocomplete="postal-code"><button name="callback" value="LOOK">Find</button>')
FIRST = HELD.format(n=1) + "</form>"
HOMES = HELD.format(n=2) + (f'<select name="{Q}_1_0"><option value="">Please choose...</option>'
                            '<option value="148000001">1 Test Road</option></select></form>')
DATES = ("<table><tr><td><strong>Collection Date</strong></td><td>Service</td></tr><tr><td>Tue 05 Jan</td><td>Recycling</td></tr>"
         "<tr><td>Tue 05 Jan</td><td>Domestic </td></tr><tr><td>Tue 29 Dec</td><td>Food </td></tr>"
         "<tr><td> &nbsp;</td><td>Green Waste</td></tr></table>")
TODAY = date(2026, 12, 24)


def _fetch(uprn, sent, dates=DATES):
    def site(req: httpx.Request):
        if req.method == "GET":
            return httpx.Response(200, text=FIRST)
        sent.append({k: v[0] for k, v in parse_qs(req.content.decode()).items()})
        return httpx.Response(200, text=dates if "next" in sent[-1] else HOMES)

    return broxbourne.fetch(LookupInput(postcode="EN8 9ZZ", uprn=uprn), today=TODAY,
                            client=httpx.Client(transport=httpx.MockTransport(site)))


def test_reads_the_next_date_of_each_bin_across_the_new_year():
    sent = []
    assert _fetch("148000001", sent) == [
        RawCollection("Recycling", date(2027, 1, 5)), RawCollection("Domestic", date(2027, 1, 5)),
        RawCollection("Food", date(2026, 12, 29))]  # and no garden bin: it has no date
    assert sent[0]["__token"] == "T1" and sent[0][f"{Q}_0_0"] == "EN8 9ZZ" and sent[0]["callback"] == "LOOK"
    assert sent[1]["__token"] == "T2" and sent[1][f"{Q}_1_0"] == "148000001"


def test_a_home_that_isnt_in_the_list_is_never_sent():
    """The site answers one with the dates of the last home it was asked about."""
    sent = []
    with pytest.raises(NoCollectionsForAddress):
        _fetch("999", sent)
    assert len(sent) == 1


@pytest.mark.parametrize("page", ["<p>Sorry</p>", DATES.replace("Tue 29 Dec", "Fri 29 Dec")])
def test_a_page_we_cant_read_is_an_error_not_a_guess(page):
    with pytest.raises(AdapterError, match="has changed"):
        _fetch("148000001", [], page)


def test_ours_first_and_the_browser_after_it():
    assert [s.module for s in candidates("E07000095", "Broxbourne")][:2] == ["BinBotBroxbourneDirect", "BroxbourneCouncil"]


@pytest.mark.parametrize("label", ["Domestic", "Domestic Collection Service", "Empty 180L Domestic"])
def test_domestic_is_general_waste(label):
    assert categorise(label) == BinCategory.general


def test_other_domestic_bins_stay_what_they_are():
    assert categorise("Domestic food caddy") == BinCategory.food
    assert categorise("Domestic Recycling") == BinCategory.recycling
    assert categorise("Domestic batteries") == BinCategory.other
