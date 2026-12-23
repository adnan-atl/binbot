"""OS Places turns us away past a number of lookups a minute, so we count our own."""
from types import SimpleNamespace

from app.services import geo


def _fresh(monkeypatch, per_minute):
    geo._os_calls.clear()
    geo._cache.clear()
    settings = SimpleNamespace(demo_mode=False, address_provider="os_places", address_fallback="ideal_postcodes",
                               os_places_api_key="os", ideal_postcodes_api_key="ip", os_places_per_minute=per_minute)
    monkeypatch.setattr(geo, "get_settings", lambda: settings)
    calls = []
    monkeypatch.setattr(geo, "_PROVIDERS", {
        "os_places": lambda s, pc: calls.append(("os", pc)) or [geo.AddressHit(uprn="1", line="1 A St", house_number="1")],
        "ideal_postcodes": lambda s, pc: calls.append(("ideal", pc)) or [geo.AddressHit(uprn="2", line="2 A St", house_number="2")]})
    return calls


def test_past_the_minute_the_other_one_answers(monkeypatch):
    calls = _fresh(monkeypatch, 2)
    real = geo.os_slot
    monkeypatch.setattr(geo, "os_slot", lambda: real(wait=0))
    assert [geo.lookup_addresses(f"E8 {i}AA")[0].uprn for i in range(3)] == ["1", "1", "2"]
    assert [c[0] for c in calls] == ["os", "os", "ideal"]


def test_old_calls_leave_the_window(monkeypatch):
    _fresh(monkeypatch, 2)
    assert geo.os_slot(wait=0) and geo.os_slot(wait=0) and not geo.os_slot(wait=0)
    geo._os_calls[0] -= 61
    geo._os_calls[1] -= 61
    assert geo.os_slot(wait=0)
    geo._os_calls.clear()
