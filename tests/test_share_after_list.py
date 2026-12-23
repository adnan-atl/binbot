"""The after-a-week test (Jan 2027): people who signed up by themselves on 22 Dec 2026 and had their
road's Christmas list still get the one share message, after a Done, once Binjamin has been
reminding them for a week."""
from datetime import UTC, date, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.models import ChangeLog, Outbox, User
from app.services import reminders as R
from app.services import xmas_lists as X
from tests.test_share_nudge import _on, _say, _send_first, _shares, _week_ago

EVENING = datetime(2026, 12, 22, 17, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _january(monkeypatch):
    """The Christmas reply to Done has ended (it runs to 3 Jan)."""
    monkeypatch.setattr(R, "_today_london", lambda: date(2027, 1, 5))


def _joined(client, db, at=EVENING, listed="sent", week=True):
    """A resident who signed up then, had their list (or didn't), and has just had a reminder."""
    uid = _on(client)
    first = _send_first(db, uid)
    if week:
        _week_ago(db, first)
    u = db.get(User, uid)
    u.created_at = at
    u.share_nudged_at = at if listed == "sent" else None
    db.add(ChangeLog(scope="user", scope_id=uid, kind=X.GOT, diff={"list": listed}))
    db.commit()
    return uid


def _bodies(db):
    return [o.body for o in _shares(db)]


def test_asked_after_done_once_with_the_usual_words(client, db, monkeypatch):
    uid = _joined(client, db)
    # once the ask has gone, share_nudged_at is a January date: pin the cut-off behind today
    monkeypatch.setattr(R, "AFTER_WEEK_LISTS_DONE", EVENING + timedelta(minutes=1))
    _say(client, "DONE")
    intro, msg = _bodies(db)
    assert intro == R.SHARE_INTRO and msg == R.share_message(db.get(User, uid))
    assert not R._in_after_week_test(db, db.get(User, uid), datetime.now(UTC) + timedelta(days=30))
    assert R.share_after_done(db, db.get(User, uid), "+447700900123") is False
    assert len(_bodies(db)) == 2


def test_not_before_a_week_of_reminders(client, db):
    _joined(client, db, week=False)
    _say(client, "DONE")
    assert _bodies(db) == []


@pytest.mark.parametrize("at", [datetime(2026, 12, 21, 23, 59, tzinfo=UTC),
                                datetime(2026, 12, 23, 0, 0, tzinfo=UTC)])
def test_only_people_who_signed_up_on_the_22nd(client, db, at):
    _joined(client, db, at=at)
    _say(client, "DONE")
    assert _bodies(db) == []


def test_not_people_who_came_through_a_link(client, db):
    uid = _joined(client, db)
    other = User(referral_code="friend12")
    db.add(other)
    db.flush()
    db.get(User, uid).referred_by_id = other.id
    db.commit()
    _say(client, "DONE")
    assert _bodies(db) == []


def test_someone_whose_list_never_went_is_asked_the_ordinary_way(client, db):
    uid = _joined(client, db, listed="none")
    assert not R._in_after_week_test(db, db.get(User, uid), datetime.now(UTC))
    _say(client, "DONE")
    assert len(_bodies(db)) == 2


def test_nothing_while_the_christmas_reply_is_on(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2027, 1, 3))
    _joined(client, db)
    _say(client, "DONE")
    assert _bodies(db) == []


def test_the_sunday_message_still_leaves_them_alone(client, db):
    _joined(client, db)
    assert R.share_nudges(db, now_utc=datetime.now(UTC) + timedelta(days=30)) == 0


def test_switched_off(client, db, monkeypatch):
    monkeypatch.setenv("SHARE_AFTER_LIST", "false")
    get_settings.cache_clear()
    _joined(client, db)
    _say(client, "DONE")
    assert _bodies(db) == []


def test_not_when_theyve_had_enough_this_week(client, db):
    """Three messages a week that nobody asked for (services/unasked.py): the ask is two of them."""
    _joined(client, db)
    for _ in range(2):
        db.add(Outbox(to_phone="+447700900123", body="Hello", kind="xmas_family", provider="demo", unasked=True,
                      created_at=datetime.now(UTC) - timedelta(days=2)))
    db.commit()
    _say(client, "DONE")
    assert _bodies(db) == []
