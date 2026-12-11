"""Wrong collection day, fixed in the chat: Wrong -> which bin (if several) -> which day. The bin
moves to that weekday and its reminders follow (a Glasgow resident typed "Sunday" and got nowhere)."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Reminder, ReminderStatus, UserBinSetting
from app.services.reminders import dispatch_due
from tests.test_flow import signup

P = "+447700900123"


def say(c, t):
    return c.post("/api/inbound", json={"phone": P, "text": t}).json()["reply"]


def _reminded(client, db):
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    dispatch_due(db, now_utc=first.send_at + timedelta(minutes=1))
    return uid, first


def test_wrong_asks_for_the_day_and_moves_the_bin(client, db):
    uid, first = _reminded(client, db)
    r = say(client, "WRONG")
    assert "Which day does your" in r or "Which bin is on the wrong day" in r
    b = db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == uid,
                                                UserBinSetting.enabled.is_(True))).first()
    if "Which bin" in r:
        assert "Which day does your" in say(client, f"wbin:{b.id}")
    reply = say(client, f"wday:{b.id}:SUN")
    assert reply.startswith("Thanks, fixed.") and "Sunday" in reply
    db.expire_all()
    s = db.get(UserBinSetting, b.id)
    assert s.override_rule["days"] == ["SUN"]
    upcoming = db.scalars(select(Reminder).where(Reminder.user_id == uid,
                                                 Reminder.status == ReminderStatus.scheduled)).all()
    mine = [x for x in upcoming if b.label in [y["label"] for y in x.bins]]
    assert mine and all(x.collection_date.weekday() == 6 for x in mine)


def test_a_tap_for_someone_elses_bin_is_ignored(client, db):
    _reminded(client, db)
    assert "Thanks, fixed." not in say(client, "wday:notmybin:SUN")
