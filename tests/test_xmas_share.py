"""Christmas share test (18 Dec - 3 Jan): on the reply to Done, the prompt arm gets a prompt and
a post with the holiday changes once; everyone gets a festive sign-off in the reply itself."""
from datetime import UTC, date, datetime

from sqlalchemy import select

from app.core.db import session_factory
from app.models import ChangeLog, CollectionEvent, Outbox, User
from app.services import reminders as R
from tests.test_share_nudge import _on as _joins
from tests.test_share_nudge import _say, _send_first


def _on(client):
    """Joined before 22 December: everybody since is asked once, the ordinary way (test_share_nudge.py)."""
    uid = _joins(client)
    with session_factory()() as s:
        s.get(User, uid).created_at = datetime(2026, 12, 21, 23, 59, tzinfo=UTC)
        s.commit()
    return uid


def _force(db, uid, arm, segment="street"):
    db.add(ChangeLog(scope="user", scope_id=uid, kind=R.XMAS_KIND, diff={"arm": arm, "segment": segment}))
    db.commit()


def _moves(db, uid):
    """Their round's council moves Fri 25 Dec -> Sat 26 Dec and Fri 1 Jan -> Sat 2 Jan."""
    rk = db.get(User, uid).property.round_key
    ev = db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == rk)).first()
    for a, b in ((date(2026, 12, 25), date(2026, 12, 26)), (date(2027, 1, 1), date(2027, 1, 2))):
        db.add(CollectionEvent(round_key=rk, bin_type_id=ev.bin_type_id, date=b, moved_from=a))
    db.commit()


def _out(db, kind):
    db.expire_all()
    return [o.body for o in db.scalars(select(Outbox).where(Outbox.kind == kind).order_by(Outbox.created_at))]


def test_prompt_arm_gets_prompt_and_post_once(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 20))
    uid = _on(client)
    _force(db, uid, "prompt")
    _moves(db, uid)
    _send_first(db, uid)
    assert _say(client, "DONE") == "Nice one \U0001F44D Enjoy Christmas, I've got the bin days covered \U0001F384"
    prompt, post = _out(db, "xmas_share")
    assert prompt.startswith("If you'd like to give your neighbours a heads-up about the Christmas changes")
    assert post.splitlines()[1:] == ["\u2022 Fri 25 Dec \u2192 Sat 26 Dec", "\u2022 Fri 1 Jan \u2192 Sat 2 Jan"]
    assert "binjamin" not in post.lower() and "website" not in post.lower()
    assert _out(db, "share") == []  # no usual share nudge during the test
    _send_first(db, uid)
    _say(client, "DONE")
    assert len(_out(db, "xmas_share")) == 2  # prompt only once


def test_control_gets_only_the_signoff_and_holidays_after_christmas(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 28))
    uid = _on(client)
    _force(db, uid, "control")
    _send_first(db, uid)
    assert _say(client, "DONE") == "Nice one \U0001F44D Enjoy the holidays, I've got the bin days covered \U0001F384"
    assert _out(db, "xmas_share") == []


def test_family_prompt_wording():
    assert R.xmas_prompt("family", date(2026, 12, 20)).startswith(
        "Your street's sorted \U0001F64C If you'd like to save your family group chat from missed Christmas bins")
    assert "missed bins over the holidays" in R.xmas_prompt("family", date(2026, 12, 27))


def test_outside_the_window_nothing_changes(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 16))
    uid = _on(client)
    _send_first(db, uid)
    assert _say(client, "DONE") == "Nice one. I'll be in touch before the next one."
    assert db.scalars(select(ChangeLog).where(ChangeLog.kind == R.XMAS_KIND)).all() == []


def test_no_real_dates_no_prompt_just_the_signoff(client, db, monkeypatch):
    """Never a generic 'check your council' message: Binjamin is the answer, not a pointer."""
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 20))
    uid = _on(client)
    _force(db, uid, "prompt", "family")
    _send_first(db, uid)
    assert _say(client, "DONE").endswith("Enjoy Christmas, I've got the bin days covered \U0001F384")
    assert _out(db, "xmas_share") == []
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == R.XMAS_KIND))
    assert not row.diff.get("sent")  # not counted as prompted


def test_xmas_preview_for_team_numbers_only(client, db, monkeypatch):
    from app.core.config import get_settings

    uid = _on(client)
    _moves(db, uid)
    assert "Nice one" not in _say(client, "XMAS PREVIEW")  # not a team number: ordinary message
    monkeypatch.setattr(get_settings(), "xmas_preview_phones", "+447700900123")
    assert _say(client, "xmas preview after") == "Nice one \U0001F44D Enjoy the holidays, I've got the bin days covered \U0001F384"
    prompt, post = _out(db, "xmas_share")
    assert "holiday changes" in prompt and post.startswith("\U0001F384") and "the holidays:" in post
    assert db.scalars(select(ChangeLog).where(ChangeLog.kind == R.XMAS_KIND)).all() == []  # not counted
    assert "Enjoy Christmas" in _say(client, "XMAS PREVIEW CONTROL")
    assert len(_out(db, "xmas_share")) == 2
