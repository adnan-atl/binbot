"""A 'move' outside a bank-holiday week is held in Slack until someone ✅s it; reminders follow
the council's new dates either way."""
from datetime import date, timedelta

from sqlalchemy import select

from app.adapters.base import RawCollection
from app.models import Outbox, Reminder
from app.services import schedule
from app.workers import monitor
from tests.test_inbox import react, slack  # noqa: F401 - the fixture
from tests.test_monitor import _signup_active, fake_adapter  # noqa: F401 - the fixture


def _move_one(fake_adapter, monkeypatch):
    tue = date.today() + timedelta(days=(1 - date.today().weekday()) % 7 + 7)
    fake_adapter["items"] = [RawCollection("Recycling", tue + timedelta(weeks=i)) for i in range(4)]
    return tue + timedelta(weeks=2)


def test_an_odd_move_is_held_until_someone_ticks_it(client, db, fake_adapter, slack, monkeypatch):
    monkeypatch.setattr(monitor, "BANK_HOLIDAYS", [date(2000, 1, 1)])  # no holiday anywhere near
    moved = _move_one(fake_adapter, monkeypatch)
    user = _signup_active(client, db)
    fake_adapter["items"] = [RawCollection("Recycling", d + (timedelta(days=1) if d == moved else timedelta()))
                             for d in (moved - timedelta(weeks=2) + timedelta(weeks=i) for i in range(4))]
    res = schedule.refresh_round(db, user.property)
    assert res.diff["moved"]
    assert monitor._propagate_change(db, user.property, res.diff) == 0
    db.commit()
    assert db.scalar(select(Outbox).where(Outbox.kind == "change")) is None  # nobody told yet
    # ...but reminders already follow the new date
    assert db.scalar(select(Reminder).where(Reminder.collection_date == moved + timedelta(days=1)))
    post = slack.posts[-1]
    assert "outside a bank-holiday week" in post["text"] and "…0123" in post["text"]
    assert "Recycling" in post["text"]
    react(post["ts"])
    db.expire_all()
    [msg] = db.scalars(select(Outbox).where(Outbox.kind == "change")).all()
    assert "moved a collection" in msg.body
    assert slack.posts[-1]["text"].startswith("Sent to 1 resident")
    react(post["ts"])  # a second ✅ sends nothing more
    db.expire_all()
    assert len(db.scalars(select(Outbox).where(Outbox.kind == "change")).all()) == 1


def test_holiday_window():
    h = monitor.BANK_HOLIDAYS[0]
    assert monitor.expected_move({"from": (h + timedelta(days=2)).isoformat(),
                                  "to": (h + timedelta(days=3)).isoformat()})
    assert not monitor.expected_move({"from": (h - timedelta(days=30)).isoformat(),
                                      "to": (h - timedelta(days=23)).isoformat()})
