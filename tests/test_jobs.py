"""One job per problem, said once, on a board that's kept up to date (services/jobs.py)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import ChangeLog, Council, Snapshot, User
from app.services import jobs
from tests.test_inbox import _on, react, say, slack  # noqa: F401

NOON = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def edits(monkeypatch, slack):  # noqa: F811
    from app.services import inbox

    done, real = [], slack.api

    def api(method, **body):
        if method == "chat.update":
            done.append(body)
        return real(method, **body)

    monkeypatch.setattr(inbox, "_api", api)
    return done


def test_the_same_problem_is_one_job_until_its_gone(db):
    assert jobs.raise_job(db, "lookup:E1", "Fife: lookups are failing", ["Its site is down."], who=["KY1"])
    assert not jobs.raise_job(db, "lookup:E1", "Fife: lookups are failing", ["Its site refuses our server."], who=["KY2", "KY1"])
    [r] = jobs.open_jobs(db)
    assert r.diff["times"] == 2 and r.diff["who"] == ["KY1", "KY2"] and r.diff["lines"] == ["Its site refuses our server."]
    assert jobs.settle(db, "lookup:E1", "back") and jobs.open_jobs(db) == [] and not jobs.settle(db, "lookup:E1")
    assert jobs.raise_job(db, "lookup:E1", "Fife: lookups are failing")  # it's back: a new one


def test_the_board_is_one_message_a_day_edited_as_things_change(db, slack, edits):
    jobs.show_board(db, NOON)
    [post] = slack.posts
    assert post["text"].splitlines()[2] == ":white_check_mark: *Nothing needs you.*" and "<@" not in post["text"]
    jobs.show_board(db, NOON + timedelta(minutes=5))
    assert edits == [] and len(slack.posts) == 1  # nothing's changed: only the time would
    jobs.raise_job(db, "dates:E2", "Hounslow: its calendar and its Christmas page disagree",
                   ["Garden is down for Wed 30 Dec. The page has no collection that day."], who=["\u20261065 \u00B7 Elm Road, TW3"])
    jobs.show_board(db, NOON + timedelta(minutes=10))
    assert [p for p in slack.posts if not p.get("thread_ts")] == [post] and edits[-1]["ts"] == post["ts"]
    assert "*Claude is on* (1)" in edits[-1]["text"] and "1 person, since" in edits[-1]["text"]
    jobs.settle(db, "dates:E2")
    jobs.show_board(db, NOON + timedelta(minutes=15))
    assert "Sorted in the last 24 hours*: Hounslow" in [e for e in edits if e["ts"] == post["ts"]][-1]["text"]
    jobs.show_board(db, NOON + timedelta(hours=20))  # next morning
    assert len([p for p in slack.posts if not p.get("thread_ts")]) == 2


def test_only_what_needs_him_tags_him_and_only_once(db, slack, edits):
    jobs.raise_job(db, "dates:1", "Which is right?", ["Two pages disagree."], who=["\u20261234 \u00B7 Elm Road, E8"], needs="adnan")
    jobs.show_board(db, NOON)
    jobs.show_board(db, NOON + timedelta(minutes=5))
    tagged = [p for p in slack.posts if "<@U0C2FMB5RHD>" in p["text"]]
    assert len(tagged) == 1 and tagged[0]["text"].splitlines()[-1] == "\u2022 \u20261234 \u00B7 Elm Road, E8"
    assert ":raising_hand: *Needs you*" in slack.posts[0]["text"]


def test_the_details_go_in_the_boards_thread_for_whoever_picks_them_up(db, slack, edits):
    jobs.show_board(db, NOON)
    assert len(slack.posts) == 1  # no jobs, no thread
    jobs.raise_job(db, "lookup:E1", "Fife: lookups are failing", ["Last one: its site is down."], who=["KY1"], raw="FifeCouncil: HTTP 502")
    jobs.show_board(db, NOON + timedelta(minutes=5))
    [_, more] = slack.posts
    assert more["thread_ts"] == slack.posts[0]["ts"] and "`lookup:E1` Fife" in more["text"] and "`FifeCouncil: HTTP 502`" in more["text"]
    assert "FifeCouncil" not in edits[-1]["text"]  # the raw error is only down there
    jobs.settle(db, "lookup:E1")
    jobs.show_board(db, NOON + timedelta(minutes=10))
    assert {"ts": more["ts"], "text": "Nothing open."}.items() <= next(e for e in edits if e["ts"] == more["ts"]).items()


def test_neither_post_outgrows_what_slack_will_edit(db, slack, edits):
    for i in range(60):
        jobs.raise_job(db, f"dates:E{i}", f"Council {i}: its calendar and its Christmas page disagree", ["Garden is down for Wed 30 Dec."] * 3,
                       who=[f"\u2026{n} \u00B7 A Very Long Road Name, SW{n}" for n in range(1000, 1010)])
    jobs.show_board(db, NOON)
    assert all(len(p["text"]) < 4000 for p in slack.posts) and "ops board" in slack.posts[1]["text"]


# ---- answers -----------------------------------------------------------------------------------

def _open(db):
    db.expire_all()
    return [(r.diff["title"], r.diff["needs"]) for r in jobs.open_jobs(db)]


def test_a_message_is_claudes_until_theres_an_answer_then_adnans_until_its_ticked(client, db, slack, edits):
    _on(client)
    say(client, "do you do bulky waste?")
    card = slack.posts[0]
    assert _open(db) == [("Waiting for an answer", "claude")]
    jobs.drafts(db), jobs.show_board(db, NOON)
    board = slack.posts[1]["text"]
    assert "Nothing needs you" in board and "*1 person waiting for an answer*: <https://slack.test/" in board and "bulky" not in board
    draft = slack.human_reply(card["ts"], "Hackney collects them: hackney.gov.uk/bulky-waste")
    jobs.drafts(db), jobs.show_board(db, NOON + timedelta(minutes=5)), jobs.show_board(db, NOON + timedelta(minutes=10))
    assert _open(db) == [("Waiting for an answer", "adnan")] and "*1 reply to tick*" in edits[-1]["text"]
    tags = [p["text"] for p in slack.posts if "ready to go" in p["text"]]
    assert len(tags) == 1 and "<@U0C2FMB5RHD>" in tags[0] and card["ts"] in tags[0]
    react(draft)
    assert _open(db) == []
    edits.clear(), slack.posts.clear()
    jobs.show_board(db)  # a new board, or an edit to today's and its thread: this runs on any day
    assert "1 message answered" in "".join(p["text"] for p in slack.posts + edits)


def test_something_else_from_them_needs_a_new_answer(client, db, slack):
    _on(client)
    say(client, "do you do bulky waste?")
    slack.human_reply(slack.posts[0]["ts"], "Hackney does.")
    jobs.drafts(db)
    say(client, "and what about garden waste?")
    jobs.drafts(db)
    assert _open(db) == [("Waiting for an answer", "claude")]


@pytest.mark.parametrize("on", [0, 1])
def test_an_ok_hand_says_theres_nothing_to_answer(client, db, slack, on):
    _on(client)
    say(client, "do you do bulky waste?"), say(client, "never mind, found it")
    react(slack.posts[on]["ts"], reaction="ok_hand")
    assert _open(db) == []


def test_an_answer_nobody_gave_is_said(client, db, slack):
    from app.models import User

    uid = _on(client)
    say(client, "do you do bulky waste?")
    now = datetime.now(timezone.utc)
    db.get(User, uid).last_inbound_at = now - timedelta(hours=25)
    db.commit()
    jobs.drafts(db)
    assert _open(db) == [] and "*Never got an answer*" in jobs.board(db)


def test_the_board_can_be_turned_off(db, slack, monkeypatch):
    monkeypatch.setattr(get_settings(), "jobs_board", False)
    jobs.show_board(db, NOON)
    assert slack.posts == []


def test_sync_opens_whats_wrong_now_and_closes_the_rest(db):
    job = {"title": "A", "lines": [], "who": ["x", "y"], "needs": "claude"}
    jobs.sync(db, "dates", {"dates:1": job, "dates:2": {**job, "title": "B"}})
    jobs.raise_job(db, "lookup:1", "Another kind")
    jobs.sync(db, "dates", {"dates:2": {**job, "title": "B", "who": ["y"]}})
    assert {(r.scope_id, len(r.diff["who"])) for r in jobs.open_jobs(db)} == {("dates:2", 1), ("lookup:1", 0)}


@pytest.mark.parametrize("raw, said", [
    ("DacorumBoroughCouncil: TimeoutException: Message: \nStacktrace:\n#0 0x60fda7cd81a2", "its site didn't answer in time"),
    ("403 Client Error: Forbidden for url: https://webforms.rochdale.gov.uk", "its site refuses our server"),
    ("SSLError: certificate verify failed", "its site has a broken security certificate"),
    ("Max retries exceeded: NameResolutionError", "its site is down"),
    ("UPRN 100 not found", "it couldn't find that address"), (None, "it gave an answer we couldn't read"),
])
def test_a_raw_error_in_plain_words(raw, said):
    assert jobs.plain(raw) == said


def test_a_lookup_is_mended_once_its_answered_and_stopped_failing(client, db):
    _on(client)
    c = db.scalar(select(Council))
    jobs.lookup_failed(db, c, "E8", "timed out")
    [r] = jobs.open_jobs(db)
    r.diff = {**r.diff, "last": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()}
    db.commit()
    db.query(Snapshot).delete()
    jobs.lookups_mended(db)
    assert jobs.open_jobs(db)
    db.add(Snapshot(round_key="x", council_id=c.id, content_hash="", raw={}))
    db.commit()
    jobs.lookups_mended(db)
    assert jobs.open_jobs(db) == []


DOWN = {"E07000042": ("Mid Devon", "MidDevonCouncil: SSLError: HTTPSConnectionPool(host='my.middevon.gov.uk', port=443): Max "
                      "retries exceeded with url: /authapi/isauthenticated?uri=x (Caused by SSLError(SSLError(1, '[SSL: "
                      "SSLV3_ALERT_HANDSHAKE_FAILURE] ssl/tls alert handshake failure (_ssl.c:1011)')))"),
        "E09000031": ("Waltham Forest", "portal.walthamforest.gov.uk: ConnectError: [SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] ssl/tls "
                      "alert handshake failure (_ssl.c:1011)")}


def test_one_supplier_down_is_one_job_not_one_a_council(db):
    from app.services.schedule import get_or_create_council

    got = {g: get_or_create_council(db, g, name) for g, (name, _) in DOWN.items()}
    jobs.raise_job(db, "lookup:E07000042", "Mid Devon: lookups are failing")
    for g, (_, error) in DOWN.items():
        jobs.lookup_failed(db, got[g], "E4", error)
    [r] = jobs.open_jobs(db)
    assert r.scope_id == "lookup:granicus" and r.diff["lines"][0].startswith("Mid Devon, Waltham Forest so far.")
    # one of them refusing a home is its own trouble, supplier or not
    jobs.lookup_failed(db, got["E07000042"], "EX16", "No bin collections found")
    assert {r.scope_id for r in jobs.open_jobs(db)} == {"lookup:granicus", "lookup:E07000042"}
    r.diff = {**r.diff, "last": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()}
    db.add(Snapshot(round_key="x", council_id=got["E09000031"].id, content_hash="", raw={}))
    db.commit()
    jobs.lookups_mended(db)
    assert [r.scope_id for r in jobs.open_jobs(db)] == ["lookup:E07000042"]


@pytest.fixture
def wakes(monkeypatch, slack):  # noqa: F811
    """Claude's scheduled task: what it was started with. status: what it answers."""
    from types import SimpleNamespace

    calls = SimpleNamespace(sent=[], status=200)
    monkeypatch.setattr(jobs.httpx, "post", lambda url, **kw: calls.sent.append((url, kw)) or SimpleNamespace(status_code=calls.status))
    monkeypatch.setattr(jobs, "_seen", set())
    monkeypatch.setattr(jobs, "_london", lambda at=None: NOON)
    monkeypatch.setattr(get_settings(), "claude_fire_url", "https://api.anthropic.com/v1/claude_code/routines/trig_1/fire")
    monkeypatch.setattr(get_settings(), "claude_fire_token", "t")
    return calls


def _in(**ago):
    return datetime.now(timezone.utc) + timedelta(**ago)


def test_claude_is_woken_once_theyve_stopped_typing_and_again_when_they_write_again(client, db, slack, wakes):
    _on(client)
    say(client, "do you do bulky waste?")
    jobs.replies(db)
    assert wakes.sent == []  # still typing, maybe
    jobs.replies(db, _in(seconds=40)), jobs.replies(db, _in(seconds=70))
    [(url, kw)] = wakes.sent
    card = next(p for p in slack.posts if "bulky" in p["text"])
    assert url.endswith("/fire") and kw["headers"]["Authorization"] == "Bearer t"
    assert kw["json"]["text"] == f"Waiting for an answer:\n\u20260123 https://slack.test/{card['ts']}"  # nothing they wrote
    say(client, "and garden waste?")
    jobs.replies(db, _in(seconds=40))
    assert len(wakes.sent) == 2


def test_other_jobs_dont_wake_claude_and_nor_does_a_reply_thats_written(client, db, slack, wakes):
    jobs.raise_job(db, "page:E2", "Moray: nobody has read its Christmas page")
    _on(client)
    say(client, "do you do bulky waste?")
    slack.human_reply(slack.posts[-1]["ts"], "Hackney does.")
    jobs.replies(db, _in(seconds=40))
    assert wakes.sent == []


@pytest.mark.parametrize("off", ["night", "no token"])
def test_claude_isnt_woken_at_night_or_until_its_set_up(client, db, slack, wakes, monkeypatch, off):
    if off == "night":
        monkeypatch.setattr(jobs, "_london", lambda at=None: NOON.replace(hour=3))
    else:
        monkeypatch.setattr(get_settings(), "claude_fire_token", "")
    _on(client)
    say(client, "do you do bulky waste?")
    jobs.replies(db, _in(minutes=1))
    assert wakes.sent == []
    monkeypatch.setattr(jobs, "_london", lambda at=None: NOON)
    monkeypatch.setattr(get_settings(), "claude_fire_token", "t")
    jobs.replies(db, _in(minutes=2))
    assert len(wakes.sent) == 1


def test_a_wake_that_fails_is_tried_again_in_five_minutes(client, db, slack, wakes):
    wakes.status = 429
    _on(client)
    say(client, "do you do bulky waste?")
    for m in (1, 2, 3):
        jobs.replies(db, _in(minutes=m))
    assert len(wakes.sent) == 1
    wakes.status = 200
    jobs.replies(db, _in(minutes=7)), jobs.replies(db, _in(minutes=15))
    assert len(wakes.sent) == 2


def test_a_task_that_wont_take_a_text_is_started_without_one(client, db, slack, wakes):
    wakes.status = 400
    _on(client)
    say(client, "do you do bulky waste?")
    jobs.replies(db, _in(minutes=1))
    assert [bool(kw["json"]) for _, kw in wakes.sent] == [True, False]


def test_the_tag_comes_with_the_answer_and_not_with_a_note_beside_it(client, db, slack, wakes):
    _on(client)
    say(client, "do you do bulky waste?")
    card = slack.posts[-1]["ts"]
    slack.human_reply(card, "Note for the team, not for them: checked on Hackney's site.")
    jobs.replies(db, _in(seconds=40))
    tags = lambda: [p["text"] for p in slack.posts if "<@U0C2FMB5RHD>" in p["text"]]
    assert tags() == [] and _open(db) == [("Waiting for an answer", "claude")]
    slack.human_reply(card, "Hackney collects them.")
    jobs.replies(db, _in(seconds=70)), jobs.replies(db, _in(seconds=100))
    assert len(tags()) == 1 and "1 reply is ready to go" in tags()[0]


def test_adnan_is_told_once_when_nobody_has_written_an_answer(client, db, slack, wakes):
    _on(client)
    say(client, "do you do bulky waste?")
    late = lambda: [p["text"] for p in slack.posts if "still waiting" in p["text"]]
    jobs.replies(db, _in(minutes=1)), jobs.replies(db, _in(minutes=20))
    assert late() == []  # woken a minute in, so it has until 21
    jobs.replies(db, _in(minutes=22)), jobs.replies(db, _in(minutes=40))
    assert len(late()) == 1 and "\u20260123" in late()[0] and "bulky" not in late()[0]


def test_the_board_counts_who_got_their_days_when_they_joined(db):
    now = datetime.now(timezone.utc)
    assert jobs.found_line(db, now) == ""
    for i, how in enumerate(["council", "council", "neighbours", "map", "manual", "seed", None]):
        db.add(User(referral_code=f"c{i}", lookup_source=how))
    db.add(User(referral_code="old", lookup_source="manual", created_at=now - timedelta(days=2)))
    db.commit()
    assert "_4 of the 5 people who gave an address got their bin days (80%)._" in jobs.board(db)


def test_deleting_an_account_takes_them_off_the_board(client, db):
    from app.models import User
    from app.services.retention import delete_account

    uid = _on(client)
    u = db.get(User, uid)
    jobs.raise_job(db, "dates:E1", "Hackney", who=[jobs.who(u), "\u20269999 \u00B7 Mill Lane, E8"])
    delete_account(db, u)
    db.commit()
    db.expire_all()
    assert jobs.open_jobs(db)[0].diff["who"] == ["\u20269999 \u00B7 Mill Lane, E8"]
    assert db.scalars(select(ChangeLog).where(ChangeLog.scope == "user", ChangeLog.scope_id == uid)).all() == []
