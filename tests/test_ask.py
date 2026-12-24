"""Questions in the board's thread, answered there (services/ask.py)."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import ChangeLog, Council, Outbox, Property, User
from app.services import ask, jobs
from tests.test_inbox import _on, slack  # noqa: F401

ADNAN = "U0C2FMB5RHD"
NOON = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)


@pytest.fixture
def board(db, slack, monkeypatch):  # noqa: F811
    """Today's board is up. Slack edits as well as posts, and gives only what's newer than `oldest`."""
    from app.services import inbox

    post, get = slack.api, slack.get

    def api(method, **body):
        if method == "chat.update":
            slack.history[body["ts"]]["text"] = body["text"]
        return post(method, **body)

    def newer(method, **p):
        got = get(method, **p)
        if p.get("oldest"):
            got["messages"] = [m for m in got["messages"] if "thread_ts" not in m or float(m["ts"]) > float(p["oldest"])]
        return got

    monkeypatch.setattr(inbox, "_api", api)
    monkeypatch.setattr(inbox, "_get", newer)
    jobs.show_board(db, NOON)
    assert ask.answer(db) == 0
    [top, mine] = slack.posts
    assert mine["thread_ts"] == top["ts"] and "ops resident 1234" in mine["text"]
    return top["ts"], lambda: slack.history[mine["ts"]]["text"]


def test_a_question_is_answered_in_the_same_message(client, db, slack, board):  # noqa: F811
    top, said = board
    _on(client)
    db.expire_all()
    before = len(slack.posts)
    slack.human_reply(top, "ops resident 0123\n\n*Sent using* <@U1|Claude>", user=ADNAN, bot_id="BCLAUDE")
    assert ask.answer(db) == 1
    assert "*ops resident 0123*" in said() and "…0123 · Elm Road, E8" in said() and "booked" in said()
    assert len(slack.posts) == before  # edited, so nobody's phone buzzes
    assert ask.answer(db) == 0  # once


def test_a_signature_on_the_end_of_the_line_isnt_part_of_the_question(db, slack, board):  # noqa: F811
    """24 Dec 2026: "ops check" on its own came back empty, looked up as a council called "sent using"."""
    top, said = board
    slack.human_reply(top, "ops check *Sent using* <@U09K21UNBTJ|Claude>", user=ADNAN)
    slack.human_reply(top, "ops check hart *Sent using* <@U09K21UNBTJ>", user=ADNAN)
    assert ask.answer(db) == 2
    assert "*ops check*\n" in said() and "*ops check hart*\n" in said() and "sent using" not in said()


def test_only_some_kinds_of_job(db, slack, board):  # noqa: F811
    top, said = board
    jobs.raise_job(db, "lookup:E07000089", "Hart: lookups are failing", ["It timed out."])
    jobs.raise_job(db, "page:E06000045", "Southampton: nobody has read its Christmas page")
    db.commit()
    slack.human_reply(top, "ops board lookup", user=ADNAN)
    ask.answer(db)
    assert "1 open" in said() and "[lookup:E07000089]" in said() and "It timed out." in said()
    assert "Southampton" not in said() and "Binjamin today" not in said()


def test_it_never_says_which_house(client, db, slack, board):  # noqa: F811
    top, said = board
    _on(client)
    db.add(Outbox(to_phone="+447700900123", body="Binjamin here! Found you at 12 Elm Road. Lovely spot.", kind="welcome", provider="stub"))
    db.commit()
    slack.human_reply(top, "ops resident 0123", user=ADNAN)
    ask.answer(db)
    assert "welcome" in said() and "12 Elm" not in said() and "12, " not in said() and "7700900123" not in said()


def test_two_questions_and_the_newest_answer_first(db, slack, board):  # noqa: F811
    top, said = board
    slack.human_reply(top, "`ops lists`\nand then\nops check nowhere", user=ADNAN)
    assert ask.answer(db) == 2
    assert said().index("*ops check nowhere*") < said().index("*ops lists*")


@pytest.mark.parametrize("text,user", [
    ("ops resident 0123", "USTRANGER"),       # not one of the people it answers
    ("oops, wrong thread", ADNAN),
    ("can you ask ops about this?", ADNAN),
])
def test_anything_else_is_left_alone(client, db, slack, board, text, user):  # noqa: F811
    top, said = board
    before = said()
    slack.human_reply(top, text, user=user)
    assert ask.answer(db) == 0 and said() == before


@pytest.mark.parametrize("text", ["ops", "ops add-page", "ops resident", "ops drop everything"])
def test_it_only_looks_things_up(db, slack, board, text):  # noqa: F811
    top, said = board
    slack.human_reply(top, text, user=ADNAN)
    ask.answer(db)
    assert "I can't look that up." in said()


def test_a_question_that_breaks_something_isnt_asked_again(db, slack, board, monkeypatch):  # noqa: F811
    from app.tools import ops

    top, said = board
    asked = []
    monkeypatch.setitem(ops.READS, "lists", lambda db, words: asked.append(1) or 1 / 0)
    slack.human_reply(top, "ops lists", user=ADNAN)
    ask.answer(db)
    ask.answer(db)
    assert asked == [1] and "That broke" in said()


def test_a_long_answer_fits_what_slack_will_edit(db, slack, board, monkeypatch):  # noqa: F811
    from app.tools import ops

    top, said = board
    monkeypatch.setitem(ops.READS, "lists", lambda db, words: (f"<{i}> a line & another" for i in range(900)))
    slack.human_reply(top, "ops lists", user=ADNAN)
    ask.answer(db)
    assert len(said()) <= jobs.SLACK_EDIT and "cut short" in said() and "&lt;1&gt; a line &amp; another" in said()
    assert said().count("```") == 2


def test_a_new_day_has_its_own_message(db, slack, board):  # noqa: F811
    top, _ = board
    jobs.show_board(db, NOON + timedelta(hours=20))
    for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == jobs.BOARD, ChangeLog.scope_id == "2026-12-24")):
        r.detected_at = datetime.now(UTC) + timedelta(hours=20)
    db.commit()
    ask.answer(db)
    assert [p["thread_ts"] == top for p in slack.posts if ask.HELP == p["text"]] == [True, False]


def test_trying_a_council_keeps_nothing_and_names_no_home(client, db, slack, board, monkeypatch):  # noqa: F811
    from app.adapters.base import AdapterError
    from app.services import schedule

    top, said = board
    _on(client)
    prop = db.scalar(select(Property).join(User, User.property_id == Property.id))
    council = db.get(Council, prop.council_id)
    kept = len(db.scalars(select(ChangeLog)).all())
    monkeypatch.setattr(schedule, "fetch_collections", lambda c, p: (_ for _ in ()).throw(
        AdapterError(f"SSLError: https://x.gov.uk/?uprn={p.uprn}&pc={p.postcode}")))
    slack.human_reply(top, f"ops try {council.name}", user=ADNAN)
    ask.answer(db)
    assert f"{council.name} fails: its site has a broken security certificate" in said()
    assert prop.uprn not in said() and prop.postcode not in said()
    assert len(db.scalars(select(ChangeLog)).all()) == kept


def test_nothing_happens_before_there_is_a_board(db, slack):  # noqa: F811
    assert ask.answer(db) == 0 and slack.posts == []


def test_a_note_that_somebodys_days_were_looked_into(client, db, slack, board):  # noqa: F811
    top, said = board
    slack.human_reply(top, "ops checked 0123", user="USOMEBODY")
    ask.answer(db)
    assert "noted" not in said()  # only from the people SLACK_ALERT_MENTION names
    slack.human_reply(top, "ops checked 0123", user=ADNAN)
    ask.answer(db)
    assert "0 people with typed-in days" in said()
