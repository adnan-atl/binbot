"""Council not answering at sign-up: the resident leaves their number, we keep asking, and
message them their days when they arrive (signup.chase_calendars). Any council."""
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select

from app.adapters.base import AdapterError, RawCollection
from app.models import Outbox, Reminder, Snapshot, User, UserBinSetting
from app.services import schedule, signup
from app.services.reminders import welcome_parts


def _down_signup(client, db, monkeypatch):
    state = {"error": AdapterError("council website is down (timed out)"), "items": []}

    def fetch(council, prop):
        if state["error"]:
            raise state["error"]
        return state["items"]

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    j = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": "10000002"}).json()
    assert j["council_down"] and not j["bins"]
    uid = j["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    user = db.get(User, uid)
    signup.activate(db, user)  # as their hi on WhatsApp does (test_said_hi.py)
    db.commit()
    return user, state


def test_welcome_says_we_are_still_waiting(client, db, monkeypatch):
    user, _ = _down_signup(client, db, monkeypatch)
    parts = welcome_parts(db, user)
    assert "I couldn't get your bin days from Hackney Council just now" in parts[-1] and "got your bin rounds" not in " ".join(parts)


def test_days_arrive_later_and_we_message_them(client, db, monkeypatch):
    user, state = _down_signup(client, db, monkeypatch)
    assert signup.waiting_for_calendar(db, user)
    assert signup.chase_calendars(db)["ready"] == 0  # just asked at sign-up: not again yet

    tue = date.today() + timedelta(days=(1 - date.today().weekday()) % 7 or 7)
    state["error"], state["items"] = None, [RawCollection("Refuse", tue),
                                             RawCollection("Refuse", tue + timedelta(weeks=1))]
    for s in db.scalars(select(Snapshot).where(Snapshot.round_key == user.property.round_key)):
        s.fetched_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    stats = signup.chase_calendars(db)
    assert stats["ready"] == 1
    db.expire_all()
    assert db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id)).all()
    assert db.scalars(select(Reminder).where(Reminder.user_id == user.id)).all()
    msg = db.scalar(select(Outbox).where(Outbox.kind == "calendar_ready"))
    assert msg and msg.body.startswith("Got them!") and "Next up" in msg.body
    assert signup.chase_calendars(db)["ready"] == 0  # once only


def test_the_sign_ups_channel_hears_when_days_arrive(client, db, monkeypatch):
    from app.core.config import get_settings
    from app.services import inbox

    user, state = _down_signup(client, db, monkeypatch)
    posts = []
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    get_settings.cache_clear()
    monkeypatch.setattr(inbox, "_api", lambda method, **kw: posts.append(kw) or {"ok": True, "ts": "1", "channel": "C1"})
    state["error"], state["items"] = None, [RawCollection("Refuse", date.today() + timedelta(days=3))]
    for s in db.scalars(select(Snapshot)):
        s.fetched_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    signup.chase_calendars(db)
    signup.chase_calendars(db)
    said = [p["text"] for p in posts if p["channel"] == "binjamin-signups"]
    assert len(said) == 1 and "…0123, who joined without any" in said[0] and "Hackney has them now." in said[0]


def test_and_when_they_tell_us_them(client, db, monkeypatch):
    from app.core.config import get_settings
    from app.services import inbox, own_days

    user, _ = _down_signup(client, db, monkeypatch)
    posts = []
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    get_settings.cache_clear()
    monkeypatch.setattr(inbox, "_api", lambda method, **kw: posts.append(kw) or {"ok": True, "ts": "1", "channel": "C1"})
    own_days.tap(db, user, "often:food:FRI:weekly")
    own_days.tap(db, user, "often:general:TUE:weekly")
    said = [p["text"] for p in posts if p["channel"] == "binjamin-signups"]
    assert len(said) == 1 and "they've told us them in the chat (Hackney)" in said[0]
