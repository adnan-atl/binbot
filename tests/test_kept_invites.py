"""Our own testers' invites survive DELETE and come back when they join again. Nobody else's do."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import ChangeLog, Outbox, Referral, Reminder, ReminderStatus, User, UserStatus
from app.services import kept_invites
from app.services.reminders import DELETED, DELETED_BUT_INVITES, dispatch_due
from app.services.retention import INACTIVE_DAYS, delete_account, purge_inactive
from tests.test_flow import signup
from tests.test_number_ownership import _say, _turn_on, live  # noqa: F401

TESTER = "+447700900123"
FRIENDS = ["+447700900201", "+447700900202", "+447700900203"]


@pytest.fixture
def ours(monkeypatch, live):  # noqa: F811
    monkeypatch.setattr(get_settings(), "keep_invites_phones", f"+447700900999, {TESTER}")


def _join(client, phone, ref=None):
    uid = signup(client, ref=ref)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": phone})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    _say(client, phone, "Hi Binny, please start my bin reminders")
    return uid


def _on(db, phone):
    db.expire_all()
    return db.scalar(select(User).where(User.phone_e164 == phone))


def _with_friends(client, db):
    """A tester with three friends, two of whom they've been told about."""
    _join(client, TESTER)
    code = _on(db, TESTER).referral_code
    for f in FRIENDS:
        _join(client, f, ref=code)
    rows = db.scalars(select(Referral).order_by(Referral.created_at)).all()
    assert len(rows) == 3
    for n, r in enumerate(rows):
        r.created_at = datetime(2026, 11, 8 + n, 9, tzinfo=UTC)
        r.announced_at = datetime(2026, 11, 20, 19, tzinfo=UTC) if n < 2 else None
    db.commit()
    return code


def _credits(db):
    db.expire_all()
    return [(r.referrer_id, r.referred_id, r.created_at.replace(tzinfo=None),
             r.announced_at and r.announced_at.replace(tzinfo=None))
            for r in db.scalars(select(Referral).order_by(Referral.created_at))]


def test_everything_comes_back_as_it_was_reset_after_reset(client, db, ours):
    code = _with_friends(client, db)
    before = _credits(db)
    for _ in range(3):
        old = _on(db, TESTER).id
        assert _say(client, TESTER, "DELETE YES") == DELETED_BUT_INVITES
        assert _on(db, TESTER) is None and not _credits(db)
        _join(client, TESTER)
        new = _on(db, TESTER)
        assert new.id != old and new.status == UserStatus.active and new.referral_code == code
        assert [c[1:] for c in _credits(db)] == [c[1:] for c in before]  # same people, dates and "told"
        assert {c[0] for c in _credits(db)} == {new.id}
        assert all(_on(db, f).referred_by_id == new.id for f in FRIENDS)
        assert not db.scalars(select(ChangeLog).where(ChangeLog.kind == kept_invites.KIND)).all()


def test_it_comes_back_when_they_rejoin_inside_whatsapp(client, db, ours):
    code = _with_friends(client, db)
    _say(client, TESTER, "DELETE YES")
    for t in ("hello", "e8 1aa", "su:addr:1", "su:bins:ok", "su:time:18:00"):
        _say(client, TESTER, t)
    assert _on(db, TESTER).status == UserStatus.pending and not _credits(db)
    _say(client, TESTER, "su:go:yes")
    assert _on(db, TESTER).referral_code == code and len(_credits(db)) == 3


def test_only_what_they_had_not_been_told_is_news(client, db, ours):
    _with_friends(client, db)
    db.execute(Referral.__table__.update().values(announced_at=datetime(2026, 11, 20, 19, tzinfo=UTC)))
    db.commit()
    _say(client, TESTER, "DELETE YES")
    _join(client, TESTER)
    first = db.scalar(select(Reminder).where(Reminder.user_id == _on(db, TESTER).id,
                                             Reminder.status == ReminderStatus.scheduled).order_by(Reminder.send_at))
    dispatch_due(db, now_utc=first.send_at + timedelta(minutes=1))
    sent = db.scalars(select(Outbox).where(Outbox.to_phone == TESTER, Outbox.kind == "reminder")).all()
    assert len(sent) == 1 and "joined with your link" not in sent[0].body


def test_everybody_elses_go_for_good(client, db, ours, monkeypatch):
    monkeypatch.setattr(get_settings(), "keep_invites_phones", "")
    code = _with_friends(client, db)
    assert _say(client, TESTER, "DELETE YES") == DELETED
    assert not _credits(db) and not db.scalars(select(ChangeLog).where(ChangeLog.kind == kept_invites.KIND)).all()
    _join(client, TESTER)
    new = _on(db, TESTER)
    assert new.referral_code != code and not _credits(db)
    assert all(_on(db, f).referred_by_id is None for f in FRIENDS)


def test_what_happened_to_the_friends_meanwhile_is_respected(client, db, ours):
    _with_friends(client, db)
    _say(client, TESTER, "DELETE YES")
    delete_account(db, _on(db, FRIENDS[0]))
    _on(db, FRIENDS[1]).referred_by_id = _on(db, FRIENDS[2]).id
    db.commit()
    _join(client, TESTER, ref=_on(db, FRIENDS[2]).referral_code)  # the tester tries a friend's own link
    new = _on(db, TESTER)
    assert new.referred_by_id == _on(db, FRIENDS[2]).id
    assert _on(db, FRIENDS[1]).referred_by_id == _on(db, FRIENDS[2]).id
    assert _on(db, FRIENDS[2]).referred_by_id is None  # they can't each have invited the other
    mine = [c for c in _credits(db) if c[0] == new.id]
    assert len(mine) == 3 and sum(c[1] is None for c in mine) == 1  # the credit stays for all three


def test_the_website_shows_the_link_they_are_about_to_get_back(client, db, ours):
    code = _with_friends(client, db)
    _say(client, TESTER, "DELETE YES")
    uid, _ = _turn_on(client, TESTER)
    shown = client.get(f"/api/users/{uid}/referral").json()
    assert shown["code"] == code and shown["link"].endswith(f"/r/{code}") and code in shown["share_text"]
    _say(client, TESTER, "Hi Binny, please start my bin reminders")
    assert _on(db, TESTER).referral_code == code


def test_a_tester_who_never_comes_back_is_forgotten(client, db, ours):
    _with_friends(client, db)
    _say(client, TESTER, "DELETE YES")
    purge_inactive(db)
    assert db.scalar(select(ChangeLog).where(ChangeLog.kind == kept_invites.KIND))
    purge_inactive(db, now_utc=datetime.now(UTC) + timedelta(days=INACTIVE_DAYS + 1))
    assert not db.scalar(select(ChangeLog).where(ChangeLog.kind == kept_invites.KIND))
