"""Never bombard people (Adnan, 23 Dec 2026): one limit on everything a resident didn't ask for, whoever
or whatever sends it (services/unasked.py)."""
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import ChangeLog, Outbox, User
from app.providers import messaging as M
from app.services import reminders as R
from app.services import unasked
from app.services import xmas_lists as X
from tests.test_inbox import PHONE, _on, react, say, slack  # noqa: F401
from tests.test_xmas_lists import (  # noqa: F401
    _calendar,
    _later,
    _round,
    _row,
    _sent,
    _trust,
    family,
    ticks,
    xmas,
)


def _setting(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def _days_pass(db, days):
    db.expire_all()
    for o in db.scalars(select(Outbox)):
        o.created_at -= timedelta(days=days)
    db.commit()


def _joined(client, db, monkeypatch):
    """Joined, and had their street's list and the family question."""
    _trust(monkeypatch), _calendar(monkeypatch)
    _on(client), _later(db)
    _days_pass(db, 1)
    assert len(_sent(db, "xmas_list")) == 2 and len(_sent(db, "xmas_family")) == 1


# ---- 23 December: seven messages in a day, then STOP -------------------------------------------

def test_a_script_cant_follow_up_a_list(client, db, slack, xmas, monkeypatch):  # noqa: F811
    _joined(client, db, monkeypatch)
    row = M.send_message(db, PHONE, "Quick update on your street's list: a weekly bin was missing.", kind="team_reply")
    db.commit()
    assert "nothing follows it up" in row.error and _sent(db, "team_reply") == []


@pytest.mark.parametrize("kind", ["team_reply", "xmas_list", "something_new"])
def test_nor_months_of_allowance_later(client, db, slack, xmas, monkeypatch, kind):  # noqa: F811
    _joined(client, db, monkeypatch)
    _days_pass(db, 8)
    _setting(monkeypatch, "UNASKED_A_WEEK", "50")
    assert "nothing follows it up" in M.send_message(db, PHONE, "Your list, again", kind=kind).error


def test_nor_can_a_tick_in_slack_and_it_says_why(client, db, slack, xmas, monkeypatch):  # noqa: F811
    from app.services import inbox

    _joined(client, db, monkeypatch)
    db.scalar(select(User)).last_inbound_at = datetime.now(UTC)
    db.commit()
    inbox._post(PHONE, "Switched on", "xmas_list")
    ts = slack.human_reply(slack.posts[-1].get("thread_ts") or slack.posts[-1]["ts"], "Quick update: your bins are Friday.")
    react(ts)
    assert _sent(db, "team_reply") == []
    assert slack.posts[-1]["text"].startswith("Not sent: they've had their list") and ":exclamation:" in slack.posts[-1]["text"]
    react(ts, reaction="exclamation")  # it's their own bins: it goes, once
    react(ts, reaction="exclamation")
    assert _sent(db, "correction") == ["Quick update: your bins are Friday."]


def test_an_answer_always_goes(client, db, slack, xmas, monkeypatch):  # noqa: F811
    _joined(client, db, monkeypatch)
    say(client, "do you do bulky waste?")
    root = slack.posts[-1].get("thread_ts") or slack.posts[-1]["ts"]
    react(slack.human_reply(root, "Hackney does."))
    react(slack.human_reply(root, "And here's the page."))  # a second thought, straight after
    assert _sent(db, "team_reply") == ["Hackney does.", "And here's the page."]
    for r in db.scalars(select(ChangeLog).where(ChangeLog.scope_id.startswith("reply:"))):
        r.diff = {**r.diff, "closed": (datetime.now(UTC) - timedelta(hours=2)).isoformat()}
    db.commit()
    react(slack.human_reply(root, "By the way, about your street"))
    assert len(_sent(db, "team_reply")) == 2 and slack.posts[-1]["text"].startswith("Not sent:")


# ---- the limit itself --------------------------------------------------------------------------

def test_three_a_week_whatever_the_kinds(client, db, slack):  # noqa: F811
    _on(client)
    went = [M.send_message(db, PHONE, "hello", kind=k).error is None for k in ("a", "b", "c", "d", "xmas_family")]
    db.commit()
    assert went == [True, True, True, False, False]
    _days_pass(db, 7)
    assert M.send_message(db, PHONE, "hello", kind="d").error is None


def test_every_way_of_sending_has_the_same_limit(client, db, slack, monkeypatch):  # noqa: F811
    _on(client)
    _setting(monkeypatch, "UNASKED_A_WEEK", "0")
    rows = [M.send_message(db, PHONE, "x", kind="news"), M.send_contact(db, PHONE, R.binjamin_card(), kind="news"),
            M.send_image(db, PHONE, b"x", "image/png", "x", kind="news"), M.send_reply(db, PHONE, "x", kind="news"),
            M.send_template_message(db, PHONE, "t", [], "x", kind="news"),
            *M.send_template_batch(db, "t", [(PHONE, [], "x")], kind="news")]
    assert len(rows) == 6 and all(r.error.startswith("Not sent:") for r in rows)
    db.commit()
    assert _sent(db, "news") == []


def test_nothing_sends_around_it():
    """WhatsApp is only ever reached through providers/messaging.py."""
    app = Path(M.__file__).parents[1]
    around = [p.name for p in app.rglob("*.py") if p != Path(M.__file__)
              and re.search(r"get_provider\(\)\s*\.send|MetaProvider|/messages\"", p.read_text())]
    assert around == []


def test_their_own_bins_and_what_they_signed_up_for_always_go(client, db, slack, monkeypatch):  # noqa: F811
    _on(client)
    _setting(monkeypatch, "UNASKED_A_WEEK", "0")
    for kind in ("reminder", "reply", "welcome", "change", "calendar_ready", "correction"):
        assert M.send_message(db, PHONE, "x", kind=kind).error is None, kind


def test_somebody_who_stopped_gets_nothing_but_answers(client, db, slack):  # noqa: F811
    _on(client)
    say(client, "STOP")
    for kind in ("team_reply", "xmas_list", "correction", "news"):
        assert "stopped" in M.send_message(db, PHONE, "x", kind=kind).error
    assert "aren't signed up" in M.send_message(db, "+447700900999", "x", kind="news").error
    say(client, "one more question for you, do you do sofas?")
    assert M.send_message(db, PHONE, "No, sorry.", kind="team_reply").error is None


def test_what_went_before_the_limit_counts(client, db, slack):  # noqa: F811
    _on(client)
    db.add_all(Outbox(to_phone=PHONE, body="x", kind=k, provider="stub") for k in ("xmas_family", "share", "share"))
    db.commit()
    assert "they've had 3" in M.send_message(db, PHONE, "x", kind="xmas_share").error


# ---- a list goes whole or not at all, and says so ----------------------------------------------

def test_no_half_lists(client, db, slack, xmas, monkeypatch):  # noqa: F811
    _trust(monkeypatch), _calendar(monkeypatch)
    _setting(monkeypatch, "UNASKED_A_WEEK", "1")
    _on(client), _later(db)
    assert _sent(db, "xmas_list") == [] and len(_sent(db, "xmas_family")) == 1
    assert _row(db).diff["list"] == "none"


def test_a_share_they_ask_for_isnt_counted(client, db, slack):  # noqa: F811
    _on(client)
    for _ in range(4):
        say(client, "menu:share")
    assert len(_sent(db, "share")) == 4 and unasked.why_not(db, PHONE, "news", 3) is None


def test_a_relatives_list_they_asked_for_goes(client, db, slack, family, monkeypatch):  # noqa: F811
    _trust(monkeypatch)
    _setting(monkeypatch, "UNASKED_A_WEEK", "0")
    _round(db)
    before = len(_sent(db, "xmas_list"))
    say(client, "E8 4QA")
    assert len(_sent(db, "xmas_list")) == before + 2
    _setting(monkeypatch, "UNASKED_A_WEEK", "50")
    _days_pass(db, 1)  # and nothing follows that one up either
    assert "nothing follows it up" in M.send_message(db, PHONE, "About mum's bins", kind="news").error


# ---- the switches ------------------------------------------------------------------------------

@pytest.mark.parametrize("off,lists,questions", [(["STREET_LISTS"], 0, 1), (["FAMILY_QUESTION"], 2, 0),
                                                 (["STREET_LISTS", "FAMILY_QUESTION"], 0, 0)])
def test_each_can_be_switched_off(client, db, slack, xmas, monkeypatch, off, lists, questions):  # noqa: F811
    _trust(monkeypatch), _calendar(monkeypatch)
    for name in off:
        _setting(monkeypatch, name, "false")
    _on(client), _later(db)
    assert len(_sent(db, "xmas_list")) == lists and len(_sent(db, "xmas_family")) == questions


def test_street_lists_are_off_unless_somebody_switches_them_on(monkeypatch):
    monkeypatch.delenv("STREET_LISTS")
    get_settings.cache_clear()
    assert get_settings().street_lists is False


def test_lists_already_waiting_dont_go_once_switched_off(client, db, slack, xmas, monkeypatch):  # noqa: F811
    _trust(monkeypatch), _calendar(monkeypatch)
    _on(client)
    _row(db).diff = {"list": "held"}
    db.commit()
    _setting(monkeypatch, "STREET_LISTS", "false")
    X.release(db)
    assert _sent(db, "xmas_list") == [] and _row(db).diff["list"] == "none"


def test_nobody_is_asked_to_share_on_a_sunday(client, db, slack):  # noqa: F811
    _on(client)
    assert R.share_nudges(db, datetime.now(UTC) + timedelta(days=60)) == 0
