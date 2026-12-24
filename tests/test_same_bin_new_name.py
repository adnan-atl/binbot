"""Cheshire East's lookup calls one bin by several of its crews' names. On 23 Dec 2026 a home's general
waste became a "Large" one overnight, a bin nobody had switched on, and its next reminder was dropped."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.adapters.base import RawCollection
from app.models import BinType, Council, Reminder, User
from app.services import schedule
from app.services.reminders import rebuild_reminders
from tests.test_lookups_that_leave_christmas_out import _home

CHESHIRE_EAST = "E06000049"


@pytest.mark.parametrize("said, kept", [
    ("Empty Bin Large General Waste", "Empty Standard General Waste"),
    ("Empty Bin Standard General Waste", "Empty Standard General Waste"),
    ("Empty Standard General Waste", "Empty Standard General Waste"),
    ("Empty Bin Standard Mixed Recycling", "Empty Standard Mixed Recycling"),
    ("Empty Bin 23L Kerbside Caddy", "Empty Bin 23L Kerbside Caddy"),
])
def test_one_bin_whatever_the_crew_calls_it(db, said, kept):
    council = schedule.get_or_create_council(db, CHESHIRE_EAST, "Cheshire East")
    assert schedule.get_or_create_bin_type(db, council, said).council_label == kept


def test_another_councils_large_bin_is_its_own(db):
    council = schedule.get_or_create_council(db, "E07000999", "Elsewhere")
    assert schedule.get_or_create_bin_type(db, council, "Empty Bin Large General Waste").council_label \
        == "Empty Bin Large General Waste"


def test_the_reminder_is_still_booked_when_the_name_changes(client, db, monkeypatch):
    due = date.today() + timedelta(days=6)
    u, _, _ = _home(client, db, [due], label="Empty Standard General Waste")
    council = u.property.council
    council.gss_code = CHESHIRE_EAST
    db.commit()
    monkeypatch.setattr(schedule, "fetch_collections", lambda *a, **k: [
        RawCollection("Empty Bin Large General Waste", d) for d in (due, due + timedelta(days=14))])
    schedule.refresh_round(db, u.property)
    rebuild_reminders(db, db.get(User, u.id))
    db.commit()
    assert due in {r.collection_date for r in db.scalars(select(Reminder).where(Reminder.user_id == u.id)) if r.bins}
    assert "Empty Bin Large General Waste" not in set(db.scalars(
        select(BinType.council_label).join(Council).where(Council.id == council.id)))
