"""Oxford: a bin with a blank next date (garden waste over Christmas) no longer fails the lookup.
Page follows oxford.gov.uk/xfp/form/142 as on 22 Dec 2026."""
from datetime import date

import httpx

from app.adapters.base import LookupInput
from app.adapters.overrides import OVERRIDES, oxford
from app.services.holidays import lookup_moves

FORM = '<form><input name="__token" value="tok"></form>'
RESULT = """<div class="editor">
<p>Your next refuse collections: Friday 01 January 2027, Friday 15 January 2027</p>
<p>Your next recycling collections: Friday 25 December 2026, Friday 08 January 2027</p>
<p>Your next garden collections:    , Friday 15 January 2027</p>
<p>Your Bin Zone is Blue</p></div>"""


def test_a_blank_date_is_skipped_and_christmas_moves():
    def answer(req):
        if req.method == "GET":
            return httpx.Response(200, text=FORM)
        assert b"__token=tok" in req.content and b"100" in req.content
        return httpx.Response(200, text=RESULT)

    items = oxford(LookupInput(postcode="OX2 1AA", uprn="100"),
                   client=httpx.Client(transport=httpx.MockTransport(answer)))
    assert [(c.label, c.date) for c in items] == [
        ("refuse", date(2027, 1, 1)), ("refuse", date(2027, 1, 15)), ("recycling", date(2026, 12, 25)),
        ("recycling", date(2027, 1, 8)), ("garden", date(2027, 1, 15))]
    assert [c.date for c in lookup_moves("E07000178", items)] == [
        date(2027, 1, 2), date(2027, 1, 15), date(2026, 12, 28), date(2027, 1, 8), date(2027, 1, 15)]
    assert OVERRIDES["OxfordCityCouncil"] is oxford
