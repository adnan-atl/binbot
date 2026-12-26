"""The one "share with neighbours" message: after a Done, or on a Sunday evening after their
collections; once each. The Sunday one waits until Binjamin has been reminding them for a week."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import ChangeLog, Outbox, Reminder, ReminderStatus, User
from app.services.reminders import dispatch_due, share_nudges
from tests.test_flow import signup


@pytest.fixture(autouse=True)
def _outside_christmas(monkeypatch):
    """These tests are about the everyday Done reply. 18 Dec - 3 Jan the Christmas share test
    changes that reply (tests/test_xmas_share.py), so pin "today" to an ordinary day."""
    from app.services import reminders as R
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 10))
    monkeypatch.setenv("SUNDAY_SHARE", "true")  # off since 23 Dec 2026 (test_unasked.py)
    get_settings.cache_clear()

PHONE = "+447700900123"
LONDON = ZoneInfo("Europe/London")


def _on(client, marketing=True):
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True,
                                                 "marketing_consent": marketing})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    return uid


def _send_first(db, uid):
    db.expire_all()
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    dispatch_due(db, now_utc=first.send_at + timedelta(minutes=1))
    return first


def _shares(db):
    db.expire_all()
    return db.scalars(select(Outbox).where(Outbox.kind == "share")).all()


def _say(client, text):
    return client.post("/api/inbound", json={"phone": PHONE, "text": text}).json()["reply"]


def _send_next(db, uid):
    db.expire_all()
    r = db.scalar(select(Reminder).where(Reminder.user_id == uid, Reminder.status == ReminderStatus.scheduled)
                  .order_by(Reminder.send_at))
    dispatch_due(db, now_utc=r.send_at + timedelta(minutes=1))


def test_the_first_done_sends_the_share_link_once(client, db):
    uid = _on(client)
    _send_first(db, uid)
    assert _shares(db) == []  # not for the reminder alone
    _say(client, "DONE")
    intro, msg = _shares(db)
    code = db.get(User, uid).referral_code
    assert intro.body.startswith("Help your community and become a certified Binfluencer")
    assert msg.body.startswith("\U0001F3A9 Thought you might like this little gem!")
    assert msg.body.endswith(f"http://localhost:8000/r/{code}")
    assert db.get(User, uid).share_nudged_at
    _send_next(db, uid)
    _say(client, "DONE")
    assert len(_shares(db)) == 2


@pytest.mark.parametrize("today", [date(2026, 12, 28), date(2027, 1, 5)])
def test_somebody_who_joined_over_christmas_is_asked_once_and_not_by_the_christmas_test_too(
        client, db, monkeypatch, today):
    from app.services import reminders as R

    monkeypatch.setattr(R, "_today_london", lambda: today)
    uid = _on(client)
    db.get(User, uid).created_at = datetime(2026, 12, 26, 15, tzinfo=LONDON)
    db.add(ChangeLog(scope="user", scope_id=uid, kind=R.XMAS_KIND, diff={"arm": "prompt", "segment": "street"}))
    db.commit()
    monkeypatch.setattr(R, "xmas_moves", lambda db, user: [(date(2027, 1, 1), date(2027, 1, 2))])
    for _ in range(2):
        _send_next(db, uid)
        assert _say(client, "DONE").startswith("Nice one")
    assert len(_shares(db)) == 2
    assert db.scalars(select(Outbox).where(Outbox.kind == "xmas_share")).all() == []


JAN = datetime(2027, 1, 5, 19, tzinfo=LONDON)


def _had_a_list(client, db, first="2026-12-27", listed="sent"):
    """Joined on Christmas Eve, had their street's list, and their first reminder went on that day."""
    from app.services import xmas_lists

    uid = _on(client)
    r = _send_first(db, uid)
    db.expire_all()
    db.get(Reminder, r.id).sent_at = datetime.fromisoformat(f"{first}T19:00:00+00:00")
    u = db.get(User, uid)
    u.created_at = u.share_nudged_at = datetime(2026, 12, 24, 12, tzinfo=LONDON)
    db.add(ChangeLog(scope="user", scope_id=uid, kind=xmas_lists.GOT, diff={"list": listed}))
    db.commit()
    return u


def _done(db, u, now):
    from app.services import reminders as R

    sent = R.share_after_done(db, u, PHONE, now)
    db.commit()
    return sent


def test_somebody_who_had_a_street_list_is_asked_once_more_in_january(client, db):
    u = _had_a_list(client, db)
    assert not _done(db, u, datetime(2026, 12, 31, 19, tzinfo=LONDON))
    assert _done(db, u, JAN) and len(_shares(db)) == 2
    db.query(Outbox).delete()  # old messages are cleared out, and still nobody is asked again
    assert not _done(db, u, JAN + timedelta(days=200))


@pytest.mark.parametrize("first,listed", [("2026-12-30", "sent"), ("2026-12-27", "none")])
def test_not_before_a_week_of_reminders_or_without_a_list(client, db, first, listed):
    assert not _done(db, _had_a_list(client, db, first, listed), JAN)


def test_not_if_they_asked_for_the_message_themselves_after_their_list(client, db):
    u = _had_a_list(client, db)
    db.add(Outbox(to_phone=PHONE, body="the message to forward", kind="share", provider="stub"))
    db.commit()
    assert not _done(db, u, JAN)


def test_their_second_ask_still_keeps_to_the_weekly_limit(client, db):
    u = _had_a_list(client, db)
    for _ in range(2):
        db.add(Outbox(to_phone=PHONE, body="Hello", kind="xmas_family", provider="stub", unasked=True,
                      created_at=JAN - timedelta(days=2)))
    db.commit()
    assert not _done(db, u, JAN) and _done(db, u, JAN + timedelta(days=7))


def test_somebody_who_asked_for_the_message_themselves_isnt_sent_it_again(client, db):
    uid = _on(client)
    _send_first(db, uid)
    db.add(Outbox(to_phone=PHONE, body="the message to forward", kind="share", provider="stub"))
    db.commit()
    _say(client, "DONE")
    assert len(_shares(db)) == 1


def test_not_while_theyre_waiting_for_an_answer_but_the_next_done_asks(client, db, monkeypatch):
    from app.services import inbox

    uid = _on(client)
    _send_first(db, uid)
    with monkeypatch.context() as m:
        m.setattr(inbox, "talking", lambda db, user, now=None: True)
        _say(client, "DONE")
        assert _shares(db) == []
    _send_next(db, uid)
    _say(client, "DONE")
    assert len(_shares(db)) == 2


def test_day_after_the_first_collection_if_they_never_tapped_done(client, db):
    uid = _on(client)
    first = _send_first(db, uid)
    same_day = datetime.combine(first.collection_date, time(11, 7), LONDON)
    assert share_nudges(db, now_utc=same_day) == 0  # collection not over yet
    next_day = same_day + timedelta(days=1)
    assert share_nudges(db, now_utc=next_day) == 0  # only a day of reminders so far
    week_on = datetime.combine(first.collection_date + timedelta(days=8), time(19, 30), LONDON)
    assert share_nudges(db, now_utc=week_on) == 1
    [msg] = _shares(db)
    assert msg.body.startswith("Hope Binny made bin day a bit easier this week")
    assert share_nudges(db, now_utc=week_on + timedelta(days=7)) == 0


def test_no_nudge_in_the_middle_of_a_conversation(client, db, monkeypatch):
    from app.services import inbox

    first = _send_first(db, _on(client))
    week_on = datetime.combine(first.collection_date + timedelta(days=8), time(19, 30), LONDON)
    with monkeypatch.context() as m:
        m.setattr(inbox, "talking", lambda db, user, now=None: True)
        assert share_nudges(db, now_utc=week_on) == 0
    assert share_nudges(db, now_utc=week_on + timedelta(days=7)) == 1  # the Sunday after


def test_nudge_goes_to_people_who_said_no_to_alfred_offers(client, db):
    """The sign-up tick box is about other Alfred services; sharing Binjamin isn't one."""
    uid = _on(client, marketing=False)
    first = _send_first(db, uid)
    week_on = datetime.combine(first.collection_date + timedelta(days=8), time(19, 30), LONDON)
    assert share_nudges(db, now_utc=week_on) == 1


def test_no_nudge_before_any_reminder_went_out(client, db):
    uid = _on(client)
    db.expire_all()
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    assert first.status == ReminderStatus.scheduled
    later = datetime.combine(first.collection_date + timedelta(days=3), time(11, 7), LONDON)
    # its reminder time has passed but the worker never sent it: no nudge about it
    assert share_nudges(db, now_utc=later) == 0


def test_real_whatsapp_waits_for_the_approved_template(client, db, monkeypatch):
    from app.providers import messaging

    class FakeMeta(messaging.StubProvider):
        name = "meta"

        def send_template(self, to_phone, name, lang, body_params, buttons=False):
            self.sent = (name, body_params)
            return messaging.SendResult(ok=True, message_id="t")

    fake = FakeMeta()
    uid = _on(client)
    first = _send_first(db, uid)
    monkeypatch.setattr(messaging, "get_provider", lambda: fake)
    monkeypatch.setattr("app.services.reminders.get_provider", lambda: fake)
    nxt = datetime.combine(first.collection_date + timedelta(days=8), time(19, 30), LONDON)
    assert share_nudges(db, now_utc=nxt) == 0  # no template yet: nothing sent, still queued
    monkeypatch.setenv("META_SHARE_TEMPLATE", "bin_share")
    get_settings.cache_clear()
    assert share_nudges(db, now_utc=nxt) == 1
    code = db.get(User, uid).referral_code
    assert fake.sent == ("bin_share", ["Binny", f"http://localhost:8000/r/{code}"])


def test_done_tapped_twice_just_says_already_sorted(client, db):
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    dispatch_due(db, now_utc=first.send_at + timedelta(minutes=1))
    assert _say(client, "DONE").startswith("Nice one.")
    assert _say(client, "DONE") == "Already sorted \U0001F44D I'll be in touch before the next one."
    db.expire_all()
    assert not db.scalars(select(ChangeLog).where(ChangeLog.kind == "unrecognised")).all()
