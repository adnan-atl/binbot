"""Every council's lookup is tried each night, and a broken one is a job (services/lookup_check.py)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.base import AdapterError, NoCollectionsForAddress, RawCollection
from app.adapters.registry import CUSTOM, AdapterSpec, load_specs
from app.models import User
from app.services import geo, jobs, lookup_check, schedule

FINE, BROKEN, DOWN, NOTHING = "E07000001", "E07000002", "E07000003", "E07000004"
NIGHT = datetime(2026, 12, 24, 2, 30, tzinfo=timezone.utc)


@pytest.fixture
def councils(monkeypatch):
    """Four councils; what each says is up to the test. Returns that, and who was asked."""
    said = {FINE: None, BROKEN: AdapterError("ValueError: Could not find results table wrapper"),
            DOWN: AdapterError("ConnectError: timed out"), NOTHING: NoCollectionsForAddress("no collections")}
    asked = []

    def fetch(council, home):
        asked.append(council.gss_code)
        if said[council.gss_code]:
            raise said[council.gss_code]
        return [RawCollection("Refuse", NIGHT.date())]

    monkeypatch.setattr(lookup_check, "CUSTOM", {})
    monkeypatch.setattr(lookup_check, "load_specs", lambda: {
        g: AdapterSpec(module=f"M{g}", gss_code=g, name=f"Council {g[-1]}", url="") for g in said})
    monkeypatch.setattr(lookup_check, "sample", lambda gss, module, sid="": lookup_check._home("E8 3PB", "1", "1"))
    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    return said, asked


def _jobs(db):
    return {j.scope_id: j.diff for j in jobs.open_jobs(db)}


def test_a_broken_lookup_is_a_job_the_first_night_and_a_site_thats_down_the_second(db, councils):
    said, asked = councils
    assert lookup_check.run(db, NIGHT) == {"ok": 1, "broken": 1, "down": 1, "untested": 1}
    assert asked.count(FINE) == 1 and asked.count(BROKEN) == 2  # asked again before anybody's told
    found = _jobs(db)
    assert set(found) == {f"lookup:{BROKEN}", lookup_check.UNTESTED}
    assert found[f"lookup:{BROKEN}"]["title"] == "Council 2: lookups are failing" and found[f"lookup:{BROKEN}"]["who"] == []
    assert "Council 4" in found[lookup_check.UNTESTED]["lines"][0]
    lookup_check.run(db, NIGHT + timedelta(days=1))
    assert f"lookup:{DOWN}" in _jobs(db)


def test_it_comes_off_once_it_answers_but_not_straight_after_failing_for_somebody(db, councils):
    said, _ = councils
    lookup_check.run(db, NIGHT)
    said[BROKEN] = None
    lookup_check.run(db, datetime.now(timezone.utc))
    assert f"lookup:{BROKEN}" in _jobs(db)
    lookup_check.run(db, datetime.now(timezone.utc) + timedelta(days=1))
    assert f"lookup:{BROKEN}" not in _jobs(db)


def test_an_address_that_used_to_have_dates_and_has_none_now_is_a_broken_lookup(db, councils):
    said, _ = councils
    said[NOTHING] = None
    lookup_check.run(db, NIGHT)
    said[NOTHING] = NoCollectionsForAddress("no collections")
    lookup_check.run(db, NIGHT + timedelta(days=1))
    assert f"lookup:{NOTHING}" in _jobs(db) and lookup_check.UNTESTED not in _jobs(db)


def test_a_suppliers_outage_is_one_job_and_goes_when_its_back(db, councils, monkeypatch):
    said, _ = councils
    monkeypatch.setattr(jobs, "supplier_down", lambda council, error: council.gss_code in (BROKEN, DOWN))
    lookup_check.run(db, NIGHT)
    assert _jobs(db)[jobs.GRANICUS]["councils"] == {BROKEN: "Council 2", DOWN: "Council 3"}
    said.update({BROKEN: None, DOWN: None})
    lookup_check.run(db, NIGHT + timedelta(days=1))
    assert jobs.GRANICUS not in _jobs(db)


def test_a_supplier_is_known_by_where_the_councils_address_leads(monkeypatch):
    from types import SimpleNamespace as N

    maidstone = N(gss_code="E07000110", name="Maidstone")
    error = "WebDriverException: Message: unknown error: net::ERR_SSL_VERSION_OR_CIPHER_MISMATCH"
    assert not jobs.supplier_down(maidstone, error)
    monkeypatch.setattr(jobs, "_leads_to", lambda host, target: host == "my.maidstone.gov.uk")
    assert jobs.supplier_down(maidstone, error)


@pytest.mark.parametrize("gss, name, host", [
    ("E07000009", "East Cambridgeshire", "eastcambs-self.achieveservice.com"),
    ("E07000046", "Torridge", "torridgedc-self.achieveservice.com"),
])
def test_a_form_at_the_suppliers_own_address_is_the_suppliers_trouble(monkeypatch, gss, name, host):
    from types import SimpleNamespace as N

    monkeypatch.setattr(jobs, "_leads_to", lambda h, target: h == host)
    assert jobs.supplier_down(N(gss_code=gss, name=name), "'NoneType' object has no attribute 'group'")


def test_shropshire_is_asked_with_a_postcode_and_castle_point_with_something_for_a_uprn():
    shropshire, castle_point = (lookup_check.sample(g, "") for g in ("E06000051", "E07000069"))
    assert shropshire.postcode and shropshire.house_number
    assert castle_point.uprn and castle_point.address_line


def test_nearly_every_council_has_an_address_to_try_and_none_costs_a_search(monkeypatch):
    monkeypatch.setattr(geo, "lookup_addresses", lambda *a, **k: pytest.fail("that costs money"))
    specs = {**CUSTOM, **load_specs()}
    homes = {g: lookup_check.sample(g, s.module, s.sample_id) for g, s in specs.items()}
    assert sum(h is None for h in homes.values()) <= 3
    assert all(h.address_line for h in homes.values() if h)


def test_it_waits_while_a_person_is_about(db, councils, monkeypatch):
    _, asked = councils
    person = User(referral_code="nightowl", last_active_at=datetime.now(timezone.utc))
    db.add(person)
    db.commit()
    waits = []

    def wait(seconds):
        assert not asked  # nobody's council is asked while they're here
        waits.append(seconds)
        if len(waits) == 2:
            person.last_active_at = datetime.now(timezone.utc) - timedelta(minutes=10)
            db.commit()

    monkeypatch.setattr(lookup_check.time, "sleep", wait)
    assert lookup_check.run(db, NIGHT)["ok"] == 1
    assert len(waits) == 2


def test_councils_it_ran_out_of_time_for_are_first_the_next_night(db, councils, monkeypatch):
    said, asked = councils
    said.update(dict.fromkeys(said))
    jobs.raise_job(db, jobs.GRANICUS, "A supplier is down")  # not asked about all of them: it stays
    clock = iter(range(100))
    monkeypatch.setattr(lookup_check.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(lookup_check, "LONGEST", timedelta(seconds=5))  # two looks at the clock a council
    assert lookup_check.run(db, NIGHT)["ok"] == 2
    assert asked == [FINE, BROKEN]
    assert jobs.GRANICUS in _jobs(db)
    asked.clear()
    monkeypatch.setattr(lookup_check, "LONGEST", timedelta(hours=2))
    lookup_check.run(db, NIGHT + timedelta(days=1))
    assert asked == [DOWN, NOTHING, FINE, BROKEN]
    assert jobs.GRANICUS not in _jobs(db)
