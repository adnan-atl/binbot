"""Christmas share test (18 Dec - 3 Jan): on the reply to Done, the prompt arm gets a prompt and
a post with the holiday changes once; everyone gets a festive sign-off as the closing message."""
from datetime import date

from sqlalchemy import select

from app.models import ChangeLog, Outbox
from app.services import reminders as R
from tests.test_share_nudge import _on, _say, _send_first


def _force(db, uid, arm, segment="street"):
    db.add(ChangeLog(scope="user", scope_id=uid, kind=R.XMAS_KIND, diff={"arm": arm, "segment": segment}))
    db.commit()


def _out(db, kind):
    db.expire_all()
    return [o.body for o in db.scalars(select(Outbox).where(Outbox.kind == kind).order_by(Outbox.created_at))]


def test_prompt_arm_gets_prompt_post_then_signoff_once(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 20))
    uid = _on(client)
    _force(db, uid, "prompt")
    _send_first(db, uid)
    assert _say(client, "DONE") == "Nice one \U0001F44D"
    prompt, post = _out(db, "xmas_share")
    assert prompt.startswith("If you'd like to give your neighbours a heads-up about the Christmas changes")
    assert post.startswith("\U0001F384") and "binjamin" not in post.lower()
    assert _out(db, "xmas_signoff") == ["Enjoy Christmas, I've got the bin days covered \U0001F384"]
    assert _out(db, "share") == []  # no usual share nudge during the test
    _send_first(db, uid)
    _say(client, "DONE")
    assert len(_out(db, "xmas_share")) == 2  # prompt only once


def test_control_gets_only_the_signoff_and_holidays_after_christmas(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 28))
    uid = _on(client)
    _force(db, uid, "control")
    _send_first(db, uid)
    _say(client, "DONE")
    assert _out(db, "xmas_share") == []
    assert _out(db, "xmas_signoff") == ["Enjoy the holidays, I've got the bin days covered \U0001F384"]


def test_family_prompt_wording():
    assert R.xmas_prompt("family", date(2026, 12, 20)).startswith(
        "Your street's sorted \U0001F64C If you'd like to save your family group chat from missed Christmas bins")
    assert "missed bins over the holidays" in R.xmas_prompt("family", date(2026, 12, 27))


def test_outside_the_window_nothing_changes(client, db, monkeypatch):
    monkeypatch.setattr(R, "_today_london", lambda: date(2026, 12, 16))
    uid = _on(client)
    _send_first(db, uid)
    assert _say(client, "DONE") == "Nice one. I'll be in touch before the next one."
    assert _out(db, "xmas_signoff") == [] and db.scalars(select(ChangeLog).where(ChangeLog.kind == R.XMAS_KIND)).all() == []


def test_xmas_preview_for_team_numbers_only(client, db, monkeypatch):
    from app.core.config import get_settings

    uid = _on(client)
    assert "Nice one" not in _say(client, "XMAS PREVIEW")  # not a team number: ordinary message
    monkeypatch.setattr(get_settings(), "xmas_preview_phones", "+447700900123")
    assert _say(client, "xmas preview family after") == "Nice one \U0001F44D"
    prompt, post = _out(db, "xmas_share")
    assert "missed bins over the holidays" in prompt and "get missed" in post
    assert _out(db, "xmas_signoff") == ["Enjoy the holidays, I've got the bin days covered \U0001F384"]
    assert db.scalars(select(ChangeLog).where(ChangeLog.kind == R.XMAS_KIND)).all() == []  # not counted
    _say(client, "XMAS PREVIEW CONTROL")
    assert len(_out(db, "xmas_share")) == 2 and _out(db, "xmas_signoff")[-1].startswith("Enjoy Christmas")
