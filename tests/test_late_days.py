"""Days that come after the welcome (the council was down, and answers later or they tell us) bring what
follows a welcome: the road's Christmas list and the family question. And a relative's bins aren't yours."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import User, UserBinSetting
from app.services import signup, xmas_lists as X
from tests import test_own_days as own
from tests.test_days_never_came import STREET, _joined, council  # noqa: F401
from tests.test_inbox import PHONE, say, slack  # noqa: F401
from tests.test_own_days import down, ordinary_weeks  # noqa: F401
from tests.test_xmas_lists import _calendar, _later, _round, _row, _sent, _trust, family, ticks, xmas  # noqa: F401


def _days_arrive(client, db, council, monkeypatch):  # noqa: F811
    _trust(monkeypatch), _calendar(monkeypatch)
    user = _joined(client, db, "14")
    user.last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    council.street = STREET
    return user


def test_the_council_answers_later(client, db, council, slack, xmas, monkeypatch):  # noqa: F811
    _days_arrive(client, db, council, monkeypatch)
    assert _row(db) is None and signup.chase_calendars(db)["ready"] == 1
    assert _sent(db, "calendar_ready") and _sent(db, "xmas_list", "xmas_family") == []  # 5 minutes later, as ever
    assert _later(db) == 1 and _later(db) == 0
    assert len(_sent(db, "xmas_list")) == 2 and len(_sent(db, "xmas_family")) == 1


def test_a_day_later_whatsapp_takes_nothing_so_nothing_is_lined_up(client, db, council, slack, xmas, monkeypatch):  # noqa: F811
    user = _days_arrive(client, db, council, monkeypatch)
    user.last_inbound_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.commit()
    assert signup.chase_calendars(db)["ready"] == 1 and _row(db) is None


def test_they_tell_us_themselves(client, db, down, slack, xmas, monkeypatch):  # noqa: F811
    monkeypatch.setenv("LISTS_BY_PAGE", "true")
    get_settings.cache_clear()
    own.waiting(client, db)
    assert _row(db) is None
    own.say(client, "give:often:food:FRI:weekly")
    assert _row(db) is None and own.say(client, "give:done").startswith("All set.")
    own.say(client, "give:done")  # twice
    assert _later(db) == 1 and _later(db) == 0
    assert _sent(db, "xmas_list") == [] and len(_sent(db, "xmas_family")) == 1  # nothing to check their days against


def test_whoever_missed_it_before_this_gets_it_after_the_deploy(client, db, council, slack, xmas, monkeypatch):  # noqa: F811
    monkeypatch.setenv("LISTS_BY_PAGE", "true")
    get_settings.cache_clear()
    user = _days_arrive(client, db, council, monkeypatch)
    with monkeypatch.context() as m:
        m.setattr(X, "days_at_last", lambda db, user: None)
        signup.chase_calendars(db)
    assert X.second_look(db) == 1 and _row(db).scope_id == user.id
    assert X.second_look(db) == 0


def test_not_somebody_who_joined_before_any_of_this(client, db, council, slack, xmas, monkeypatch):  # noqa: F811
    user = _days_arrive(client, db, council, monkeypatch)
    user.created_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    db.commit()
    signup.chase_calendars(db)
    X.second_look(db)
    assert _row(db) is None


# ---- a relative's bins ---------------------------------------------------------------------------

def _bins(db):
    db.expire_all()
    return len(db.scalars(select(UserBinSetting)).all())


@pytest.mark.parametrize("text", ["Can you add my mum's bins too?", "add bins for my parents please", "Can you add my mums bins",
                                  "Could you do my mum and dad\u2019s bins?", "Can you add my gran too"])
def test_a_relatives_bins_are_the_family_question(client, db, slack, family, text):  # noqa: F811
    before = _bins(db)
    assert say(client, text) == "Lovely. What's their postcode?"
    _round(db)
    assert say(client, "E8 4QA") == X.ON_IT and _bins(db) == before


@pytest.mark.parametrize("text", ["Can you add my mum's bins too?", "Please could you add my neighbour, her bins are Tuesday"])
def test_or_one_for_the_team(client, db, slack, family, monkeypatch, text):  # noqa: F811
    if "mum" in text:
        monkeypatch.setattr(X, "_today", lambda: date(2027, 3, 1))
    assert say(client, text) == "" and text in slack.posts[-1]["text"]


@pytest.mark.parametrize("text,reply", [("Can I add another bin please?", "Which bin?"), ("Add the garden bin, my son says it's missing", "Garden waste:")])
def test_their_own_are_still_theirs(client, db, slack, family, text, reply):  # noqa: F811
    assert say(client, text).startswith(reply)


def test_a_question_about_them_isnt_a_request(client, db, slack, family):  # noqa: F811
    for text in ("Do I put my mum's bins out tonight?", "My neighbour's bins were collected but not mine"):
        assert X.handle(db, db.get(User, family), PHONE, text) is None
