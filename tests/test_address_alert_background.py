"""Every address lookup costs money, so only somebody who needs one gets one: the weekly check on every
street would have come to 4p a street a week. And only their lookups can raise the alarm."""
from types import SimpleNamespace

import httpx
import pytest

from app.services import geo


@pytest.fixture
def asked(monkeypatch):
    calls = []

    def answer(s, pc):
        calls.append(pc)
        if pc == "SW16 1LP":
            raise httpx.ReadTimeout("The read operation timed out")
        return [geo.AddressHit(uprn="1", line="1 A Street", house_number="1")]

    monkeypatch.setitem(geo._PROVIDERS, "ideal_postcodes", answer)
    monkeypatch.setattr(geo, "get_settings", lambda: SimpleNamespace(
        demo_mode=False, address_provider="ideal_postcodes", address_fallback="none", ideal_postcodes_api_key="ip"))
    geo._cache.clear()
    yield calls
    geo._cache.clear()


def test_a_routine_check_never_pays(asked):
    assert geo.lookup_addresses("E8 3PB", paid_ok=False) == [] and asked == []
    geo.lookup_addresses("E8 3PB")  # somebody joins there
    assert geo.lookup_addresses("E8 3PB", paid_ok=False)[0].uprn == "1" and asked == ["E8 3PB"]


def test_only_somebody_joining_raises_the_alarm(asked, monkeypatch):
    told = []
    monkeypatch.setattr("app.services.jobs.address_search_failed", lambda pc, e, refused: told.append(pc))
    assert geo.lookup_addresses("SW16 1LP", paid_ok=False) == [] and told == []
    assert geo.lookup_addresses("SW16 1LP") == [] and told == ["SW16 1LP"]
