"""'26 OLD MUSTARD MILL' as the house number: councils that match on the number alone find
nothing (Norwich, 10 Nov 2026). Retry with plainer forms before giving up."""
from datetime import date

import pytest

from app.adapters.base import AdapterError, LookupInput, RawCollection
from app.adapters.registry import AdapterSpec
from app.adapters.ukbcd import UKBCDAdapter, paon_alternatives


def test_alternatives():
    assert paon_alternatives("26 OLD MUSTARD MILL") == ["26", "OLD MUSTARD MILL"]
    assert paon_alternatives("Flat 3, 18") == ["3", "18"]
    assert paon_alternatives("12A") == []
    assert paon_alternatives("12") == []
    assert paon_alternatives("Rose Cottage") == []
    assert paon_alternatives(None) == []


def _adapter(monkeypatch, fail_unless, browser=False):
    spec = AdapterSpec(module="NorwichCityCouncil", gss_code="E07000148", name="Norwich", url="",
                       needs_postcode=True, needs_house_number=True, needs_browser=browser)
    tried = []

    def once(self, lookup):
        tried.append(lookup.house_number)
        if lookup.house_number != fail_unless:
            raise AdapterError("NorwichCityCouncil: AttributeError: 'NoneType' object has no attribute 'find'")
        return [RawCollection("Refuse", date(2026, 11, 17))]

    monkeypatch.setattr(UKBCDAdapter, "_fetch_once", once)
    return UKBCDAdapter(spec), tried


def test_retries_with_the_number(monkeypatch):
    a, tried = _adapter(monkeypatch, "26")
    got = a._fetch_direct(LookupInput(postcode="NR1 2GE", house_number="26 OLD MUSTARD MILL"))
    assert got[0].label == "Refuse" and tried == ["26 OLD MUSTARD MILL", "26"]


def test_gives_up_with_the_first_error(monkeypatch):
    a, tried = _adapter(monkeypatch, "never")
    with pytest.raises(AdapterError, match="NoneType"):
        a._fetch_direct(LookupInput(postcode="NR1 2GE", house_number="26 OLD MUSTARD MILL"))
    assert tried == ["26 OLD MUSTARD MILL", "26", "OLD MUSTARD MILL"]


def test_browser_scrapers_get_one_retry(monkeypatch):
    a, tried = _adapter(monkeypatch, "never", browser=True)
    with pytest.raises(AdapterError):
        a._fetch_direct(LookupInput(postcode="NR1 2GE", house_number="26 OLD MUSTARD MILL"))
    assert len(tried) == 2


def test_no_retry_when_the_site_is_down(monkeypatch):
    spec = AdapterSpec(module="X", gss_code="E0", name="X", url="", needs_house_number=True)
    tried = []

    def once(self, lookup):
        tried.append(lookup.house_number)
        raise AdapterError("X: timed out after 60s")

    monkeypatch.setattr(UKBCDAdapter, "_fetch_once", once)
    with pytest.raises(AdapterError):
        UKBCDAdapter(spec)._fetch_direct(LookupInput(postcode="NR1 2GE", house_number="26 OLD MUSTARD MILL"))
    assert tried == ["26 OLD MUSTARD MILL"]


def test_our_own_scrapers_get_the_retry_too(monkeypatch):
    from app.adapters import overrides
    tried = []

    def fake(lookup):
        tried.append(lookup.house_number)
        if lookup.house_number != "26":
            raise AdapterError("castlepoint: no such address")
        return [RawCollection("Refuse", date(2026, 11, 17))]

    monkeypatch.setitem(overrides.OVERRIDES, "CastlepointDistrictCouncil", fake)
    spec = AdapterSpec(module="CastlepointDistrictCouncil", gss_code="E07000069", name="Castle Point",
                       url="", needs_house_number=True)
    got = UKBCDAdapter(spec)._fetch_direct(LookupInput(postcode="SS8 0AA", house_number="26 OLD MUSTARD MILL"))
    assert got and tried == ["26 OLD MUSTARD MILL", "26"]


def test_a_house_goes_to_the_council_in_capitals_whoever_found_the_address(monkeypatch):
    """23 Dec 2026: the address search changed from "WILLOW HOUSE" to "Willow House", and Guildford's
    list, all in capitals, had no such home. The council's site was fine."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "scraper_url", "")
    a, tried = _adapter(monkeypatch, "WILLOW HOUSE", browser=True)
    seen = []
    direct = UKBCDAdapter._fetch_direct
    monkeypatch.setattr(UKBCDAdapter, "_fetch_direct", lambda self, x: seen.append(x) or direct(self, x))
    a.fetch(LookupInput(postcode="NR1 2GE", uprn="1", house_number="Willow House",
                        address_line="Willow House, Elm Road, Norwich, NR1 2GE"))
    assert tried == ["WILLOW HOUSE"]
    assert seen[0].address_line == "WILLOW HOUSE, ELM ROAD, NORWICH, NR1 2GE"


def test_the_scraper_container_gets_capitals_too(monkeypatch):
    from app.core.config import get_settings
    from app.scraper import client

    sent = []
    monkeypatch.setattr(get_settings(), "scraper_url", "http://scraper")
    monkeypatch.setattr(client, "remote_fetch", lambda spec, x: sent.append(x) or [])
    a, _ = _adapter(monkeypatch, "never")
    a.fetch(LookupInput(postcode="NR1 2GE", house_number="Flat 3, 18a", address_line=None))
    assert (sent[0].house_number, sent[0].address_line) == ("FLAT 3, 18A", None)
