"""Every address lookup costs money, so only somebody who needs one gets one: the weekly check on every
street would have come to 4p a street a week. And only their lookups can raise the alarm."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from app.models import ChangeLog, User
from app.services import geo, jobs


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


def test_a_search_belongs_to_the_person_who_made_it(asked):
    """Ideal Postcodes' rule: next door needs a search of their own. The same person, trying again, doesn't."""
    for who in ("+447700900001", "+447700900001", "+447700900002"):
        assert geo.lookup_addresses("E8 3PB", asker=who)
    assert asked == ["E8 3PB", "E8 3PB"]
    assert geo.lookup_addresses("E8 3PB") and len(asked) == 2  # the rest of their own sign-up


def test_only_somebody_joining_raises_the_alarm(asked, monkeypatch):
    told = []
    monkeypatch.setattr("app.services.jobs.address_search_failed", lambda pc, e, refused: told.append(pc))
    assert geo.lookup_addresses("SW16 1LP", paid_ok=False) == [] and told == []
    assert geo.lookup_addresses("SW16 1LP") == [] and told == ["SW16 1LP"]


def test_every_lookup_is_counted_and_the_board_says_what_it_cost(asked, db, monkeypatch):
    for pc in ("E8 3PB", "E8 3PB", "E8 3PD"):  # the second is remembered from the first
        geo.lookup_addresses(pc)
    monkeypatch.setattr(geo, "ASKED_BY", "worker")
    geo.lookup_addresses("E8 3PE")
    rows = db.scalars(select(ChangeLog).where(ChangeLog.kind == jobs.SPENT)).all()
    assert [(r.scope_id, r.diff["by"]) for r in rows] == [("E8 3PB", "api"), ("E8 3PD", "api"), ("E8 3PE", "worker")]
    assert jobs.board(db).endswith("_3 address lookups, about £0.12. 1 of them was our own._")


def test_running_far_ahead_of_the_people_joining_is_said(db):
    def spend(n):
        db.add_all([ChangeLog(scope="service", scope_id="x", kind=jobs.SPENT, diff={"by": "api"}) for _ in range(n)])
        db.commit()
        jobs.spending(db)
        return [j.diff["lines"][0] for j in jobs.open_jobs(db, "spend")]

    assert spend(100) == []
    assert spend(20) == ["120 in 24 hours, about £4.80, and 0 people joined. 0 were our own."]
    db.add_all([User(referral_code=f"r{i}") for i in range(30)])
    assert spend(0) == []
    assert jobs.spent_line(db, datetime.now(timezone.utc) + timedelta(days=2)) == ""


def test_what_we_spend_by_ourselves_has_a_ceiling(asked, db, monkeypatch):
    """However many people there are: a stuck street once a week, and OURS_A_DAY in all."""
    monkeypatch.setattr(geo, "ASKED_BY", "worker")
    monkeypatch.setattr(jobs, "OURS_A_DAY", 2)
    geo.lookup_addresses("E8 3PB")
    geo._cache.clear()  # the next day, or after a restart
    assert geo.lookup_addresses("E8 3PB") == [] and asked == ["E8 3PB"]  # not again this week
    geo.lookup_addresses("E8 3PD")
    assert geo.lookup_addresses("E8 3PE") == [] and len(asked) == 2  # that's today's
    monkeypatch.setattr(geo, "ASKED_BY", "api")
    assert geo.lookup_addresses("E8 3PE") and geo.lookup_addresses("E8 3PB")  # somebody joining always gets theirs
    for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == jobs.SPENT)):
        r.detected_at -= timedelta(days=8)
    db.commit()
    geo._cache.clear()
    monkeypatch.setattr(geo, "ASKED_BY", "worker")
    assert geo.lookup_addresses("E8 3PB")
