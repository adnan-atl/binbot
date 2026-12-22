"""Waltham Forest's own lookup, asked directly. Rows as the council returned them, 22 Dec 2026."""
from datetime import date

import httpx
import pytest

from app.adapters.base import LookupInput, NoCollectionsForAddress
from app.adapters.overrides import waltham_forest
from app.adapters.registry import candidates

ROWS = [("Domestic Waste Collection Service", "Monday 28 December"), ("Domestic Waste Collection Service", " NaN "),
        ("Food Waste Collection Service", "Monday 28 December"), ("Garden Waste Collection Service", "Monday 4 January"),
        ("Recycling Collection Service", "Monday 28 December")]


def _fetch(rows):
    def answer(req):
        if req.url.path.endswith("isauthenticated"):
            return httpx.Response(200, json={"auth-session": "x"})
        data = {str(i): {"ServiceName": n, "NextCollectionDate": d} for i, (n, d) in enumerate(rows)}
        return httpx.Response(200, json={"integration": {"transformed": {"rows_data": data or []}}})
    with httpx.Client(transport=httpx.MockTransport(answer)) as c:
        return waltham_forest(LookupInput(postcode="E17 1AA", uprn="0001"), client=c, today=date(2026, 12, 22))


def test_next_dates_across_new_year():
    got = {c.label: c.date for c in _fetch(ROWS)}
    assert got == {"Domestic Waste": date(2026, 12, 28), "Food Waste": date(2026, 12, 28),
                   "Garden Waste": date(2027, 1, 4), "Recycling": date(2026, 12, 28)}


def test_nothing_listed():
    with pytest.raises(NoCollectionsForAddress):
        _fetch([])


def test_goes_before_the_browser_one():
    assert [c.module for c in candidates("E09000031", "Waltham Forest")][:2] == ["BinBotWalthamForestDirect", "WalthamForest"]
