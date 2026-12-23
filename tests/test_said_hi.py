"""The website ends with "Hi Binjamin, please start my bin reminders", ready to send. Whoever sends it wants
one thing. On 23 Dec 2026 anyone whose council hadn't answered, and who had left their number to be sent
their days later, was asked for their postcode instead, and again each time they said it."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.adapters.base import AdapterError, RawCollection
from app.models import Outbox, Snapshot, User, UserBinSetting, UserStatus
from app.services import jobs, schedule, signup, xmas_lists
from app.services.reminders import hi_text
from tests.test_number_ownership import _say, live  # noqa: F401

ME = "+447700900123"


def _joined(client, monkeypatch, items=None):
    """Finished on the website, up to "say hi". items: what the council answers, or nothing: it's down."""
    def fetch(council, prop):
        if items is None:
            raise AdapterError("Fake: adapter needs uprn")
        return items

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    uid = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": "10000002"}).json()["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    return uid


def _user(db, uid):
    db.expire_all()
    return db.get(User, uid)


@pytest.mark.parametrize("today", [date(2026, 12, 10), date(2026, 12, 23)])
def test_a_council_that_didnt_answer_doesnt_stop_them_starting(client, db, live, monkeypatch, today):  # noqa: F811
    monkeypatch.setattr(xmas_lists, "_today", lambda: today)
    uid = _joined(client, monkeypatch)
    reply = _say(client, ME, hi_text())
    assert "I couldn't get your bin days from" in reply and "postcode" not in reply
    assert _user(db, uid).status == UserStatus.active and signup.waiting_for_calendar(db, db.get(User, uid))
    # The council's back: their days arrive by themselves
    soon = date.today() + timedelta(days=4)
    monkeypatch.setattr(schedule, "fetch_collections", lambda council, prop: [
        RawCollection("Refuse", soon), RawCollection("Refuse", soon + timedelta(days=7))])
    for s in db.scalars(select(Snapshot)):
        s.fetched_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    assert signup.chase_calendars(db)["ready"] == 1
    assert db.scalar(select(Outbox).where(Outbox.kind == "calendar_ready")).body.startswith("Got them!")


def test_somebody_who_was_stuck_only_has_to_say_it_once_more(client, db, live, monkeypatch):  # noqa: F811
    uid = _joined(client, monkeypatch, [RawCollection("Refuse", date.today() + timedelta(days=3))])
    u = _user(db, uid)
    u.wa_step, u.wa_data = "postcode", {}
    db.commit()
    assert _say(client, ME, hi_text()).startswith("Binny here!")
    assert _user(db, uid).status == UserStatus.active and db.get(User, uid).wa_step is None


def test_half_way_through_joining_in_the_chat_it_skips_to_the_terms(client, db, live):  # noqa: F811
    for text in ("hello", "E8 3PB", "su:addr:0"):
        _say(client, ME, text)
    u = db.scalar(select(User))
    assert u.wa_step == "bins" and u.consent_at is None
    assert "agree to our terms" in _say(client, ME, hi_text())
    assert _say(client, ME, "su:go:yes").startswith("Binny here!")


def test_from_a_number_nobody_typed_it_asks_which_sign_up_is_theirs(client, db, live, monkeypatch):  # noqa: F811
    uid = _joined(client, monkeypatch, [RawCollection("Refuse", date.today() + timedelta(days=3))])
    other = "+447700900888"
    _say(client, other, "hello")  # already asked for a postcode
    assert "send me the postcode you used and I'll find it" in _say(client, other, hi_text())
    assert _say(client, other, "E8 3PB").startswith("Binny here!")
    assert _user(db, uid).phone_e164 == other and db.get(User, uid).status == UserStatus.active


def test_anyone_who_asked_to_start_and_isnt_on_is_a_job(client, db, live, monkeypatch):  # noqa: F811
    uid = _joined(client, monkeypatch, [RawCollection("Refuse", date.today() + timedelta(days=3))])
    later = datetime.now(timezone.utc) + timedelta(minutes=15)
    assert jobs.never_started(db, later) == 0  # they haven't written yet
    u = _user(db, uid)
    u.wa_step = "postcode"
    db.commit()
    assert jobs.never_started(db) == 0 and jobs.never_started(db, later) == 1  # give them ten minutes
    [job] = jobs.open_jobs(db, "stuck")
    assert job.diff["who"] == ["\u20260123 \u00B7 E8"] and job.diff["needs"] == "claude"
    _say(client, ME, hi_text())
    assert jobs.never_started(db, later) == 0 and jobs.open_jobs(db, "stuck") == []
    assert db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == uid)).all()
