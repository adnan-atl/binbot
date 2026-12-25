"""A collection found to have moved at night: dates and reminders change at once, the message waits for the
morning and goes once."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.adapters.base import RawCollection
from app.models import ChangeLog, Outbox, Reminder
from app.services import schedule
from app.workers import monitor
from tests.test_monitor import _signup_active, fake_adapter  # noqa: F401 - the fixture


def at(hour, minute=0, days=0):
    return datetime.combine(date.today() + timedelta(days=days), time(hour, minute), ZoneInfo("Europe/London"))


def told(db):
    db.expire_all()
    return [m.body for m in db.scalars(select(Outbox).where(Outbox.kind == "change")).all()]


@pytest.fixture
def home(client, db, fake_adapter, monkeypatch):  # noqa: F811
    """Somebody whose recycling goes in ten days, and a way to have the council move it."""
    day = date.today() + timedelta(days=10)
    monkeypatch.setattr(monitor, "BANK_HOLIDAYS", [day])
    fake_adapter["items"] = [RawCollection("Recycling", day)]
    user = _signup_active(client, db)

    def move(to, now):
        fake_adapter["items"] = [RawCollection("Recycling", to)]
        res = schedule.refresh_round(db, user.property)
        assert res.diff["moved"]
        n = monitor._propagate_change(db, user.property, res.diff, now=now)
        db.commit()
        return n

    return user, day, move


def _day(d):
    return d.strftime("%a %-d %b")


def test_found_at_night_told_once_in_the_morning(db, home):
    _, day, move = home
    new = day + timedelta(days=1)
    assert move(new, at(23, 45)) == 0
    assert told(db) == []
    assert db.scalar(select(Reminder).where(Reminder.collection_date == new))  # reminders don't wait
    assert monitor.tell_waiting(db, at(23, 50))["told"] == 0
    assert monitor.tell_waiting(db, at(7, 59, days=1))["told"] == 0
    assert monitor.tell_waiting(db, at(8, 0, days=1)) == {"rounds": 1, "told": 1}
    [body] = told(db)
    assert f"{_day(day)} -> {_day(new)}" in body
    assert db.scalar(select(ChangeLog).where(ChangeLog.kind == "dates_changed")).users_notified == 1
    assert monitor.tell_waiting(db, at(8, 5, days=1))["told"] == 0
    assert len(told(db)) == 1


@pytest.mark.parametrize("hour,minute,waits", [(8, 0, False), (20, 59, False), (21, 0, True), (7, 59, True)])
def test_the_hours(db, home, hour, minute, waits):
    _, day, move = home
    assert move(day + timedelta(days=1), at(hour, minute)) == (0 if waits else 1)


def test_moved_twice_in_a_night_is_one_move(db, home):
    _, day, move = home
    move(day + timedelta(days=1), at(23))
    move(day + timedelta(days=2), at(1, days=1))
    monitor.tell_waiting(db, at(8, days=1))
    [body] = told(db)
    assert f"{_day(day)} -> {_day(day + timedelta(days=2))}" in body
    assert _day(day + timedelta(days=1)) not in body


def test_there_and_back_again_says_nothing(db, home):
    _, day, move = home
    move(day + timedelta(days=1), at(23))
    move(day, at(1, days=1))
    assert monitor.tell_waiting(db, at(8, days=1))["told"] == 0
    assert told(db) == []


def test_changed_again_before_the_morning_without_a_word(db, home, fake_adapter):  # noqa: F811
    """The 4am check changes dates and tells nobody: what we'd have said is no longer so."""
    user, day, move = home
    move(day + timedelta(days=1), at(23))
    fake_adapter["items"] = [RawCollection("Recycling", day + timedelta(days=3))]
    schedule.refresh_round(db, user.property)
    assert monitor.tell_waiting(db, at(8, days=1))["told"] == 0
    assert told(db) == []


def test_moved_to_the_coming_morning_goes_at_once(db, home, monkeypatch):
    _, _, move = home
    monkeypatch.setattr(monitor, "BANK_HOLIDAYS", [date.today()])
    assert move(date.today() + timedelta(days=3), at(12)) == 1  # so it can come forward from there
    assert move(date.today() + timedelta(days=1), at(22)) == 1


def test_who_joined_since_has_the_new_days_already(db, home):
    user, day, move = home
    move(day + timedelta(days=1), at(23))
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == "dates_changed"))
    user.created_at = row.detected_at + timedelta(minutes=5)
    db.commit()
    assert monitor.tell_waiting(db, at(8, days=1))["told"] == 0
