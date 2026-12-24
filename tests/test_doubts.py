"""A reminder for a day nobody can vouch for is known about before it goes (services/doubts.py)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import Outbox, Reminder, ReminderStatus, User
from app.services import doubts, jobs, reminders, xmas_check as C
from app.tools import ops
from tests.test_inbox import _on, slack  # noqa: F401
from tests.test_jobs import edits  # noqa: F401
from tests.test_lists_by_page import GSS, PAGE, _calendar, _d, _page, strangers  # noqa: F401
from tests.test_xmas_lists import xmas  # noqa: F401

# Friday's bins go on Monday 28 Dec, and Monday's on the Tuesday
nobody_knows = doubts.nobody_knows  # the real one, before conftest makes every day a sure one
MOVES = {**PAGE, "moves": {"2026-12-25": "2026-12-28", "2026-12-28": "2026-12-29", "2027-01-01": "2027-01-02"}}
EVENING = datetime(2026, 12, 27, 16, 0, tzinfo=timezone.utc)
THE_DAY = date(2026, 12, 27)


def _at(day, hour):
    return datetime(2026, 12, day, hour, 45, tzinfo=timezone.utc)


def _booked(db, client, label="Blue bin", on="1228", at=EVENING):
    u = db.get(User, _on(client))
    db.query(Reminder).delete()
    r = Reminder(user_id=u.id, collection_date=_d(on), bins=[{"label": label, "category": "recycling"}], send_at=at)
    db.add(r)
    db.commit()
    return u, r


def _soon(db):
    db.expire_all()
    return [r.diff for r in jobs.open_jobs(db, "soon")]


@pytest.fixture
def in_doubt(client, db, monkeypatch, slack):  # noqa: F811
    """One date from the council, and the page moves that day too: it could be either round's."""
    _calendar(monkeypatch, {"recycling": "1228"}), _page(monkeypatch, MOVES)
    return _booked(db, client)


def test_its_a_job_two_days_before_with_the_time_it_goes(db, in_doubt):
    jobs.check_everyone(db, date(2026, 12, 24))
    assert _soon(db) == []  # there's time yet
    jobs.check_everyone(db, date(2026, 12, 26))
    [job] = _soon(db)
    assert job["title"] == "Sun 27 Dec: 1 reminder for a day nobody can vouch for" and job["needs"] == "claude"
    assert job["lines"] == ["Hackney: Blue bin: only Mon 28 Dec is published, and the page moves that day too."]
    assert job["who"][0].endswith("Blue bin on Mon 28 Dec, goes 16:00") and job["due"] == EVENING.isoformat()


def test_it_comes_before_everything_older_on_the_board_and_in_its_thread(db, in_doubt):
    for i in range(jobs.SHOWN + 5):
        jobs.raise_job(db, f"lookup:{i}", f"Council {i}: lookups are failing", ["Its site is down."])
    jobs.check_everyone(db, date(2026, 12, 26))
    said = jobs.board(db, _at(26, 12)).splitlines()
    assert "Sun 27 Dec: 1 reminder" in said[said.index(next(x for x in said if "Claude is on" in x)) + 1]
    assert "first one goes Sun 16:00" in "".join(said)
    assert jobs.details(db).startswith("`soon:2026-12-27`")


def test_adnan_is_told_once_on_the_day_itself(db, in_doubt, slack, edits):  # noqa: F811
    jobs.check_everyone(db, date(2026, 12, 26))
    jobs.show_board(db, _at(26, 12))
    assert not [p for p in slack.posts if "<@U0C2FMB5RHD>" in p["text"]]
    for _ in range(2):
        jobs.check_everyone(db, THE_DAY)
        jobs.show_board(db, _at(27, 12))
    [told] = [p["text"] for p in slack.posts if "<@U0C2FMB5RHD>" in p["text"]]
    assert "nobody can vouch for" in told and "go out saying we couldn't confirm" in told and "goes 16:00" in told


def test_one_nobody_settled_is_said_to_have_gone_not_sorted(db, in_doubt, slack):  # noqa: F811
    jobs.check_everyone(db, THE_DAY)
    in_doubt[1].status = ReminderStatus.sent
    db.commit()
    jobs.check_everyone(db, THE_DAY)
    [job] = _soon(db)
    assert job["who"][0].endswith("went 16:00") and job["due"] is None and job["needs"] == "claude"
    jobs.check_everyone(db, date(2026, 12, 28))
    assert _soon(db) == []
    said = jobs.board(db)
    assert "Went out with nobody sure of the day*: Sun 27 Dec: 1 reminder" in said and "Sorted" not in said


def test_it_comes_off_when_the_days_agree(db, in_doubt, monkeypatch, slack):  # noqa: F811
    jobs.check_everyone(db, date(2026, 12, 26))
    _calendar(monkeypatch, {"recycling": "1211 1218 1228 0102"})  # Fridays: the council has put more dates in
    jobs.check_everyone(db, date(2026, 12, 26))
    assert _soon(db) == [] and "Went out" not in jobs.board(db)


def test_only_the_bin_in_doubt_counts(client, db, monkeypatch, slack):  # noqa: F811
    _calendar(monkeypatch, {"recycling": "1217 1224 1231 0107", "garden": "1230"})
    _page(monkeypatch, {**MOVES, "moves": {"2026-12-25": "2026-12-28"}})  # nothing said about garden waste
    _, r = _booked(db, client, "Blue bin", on="1231", at=EVENING)
    jobs.check_everyone(db, date(2026, 12, 26))
    assert _soon(db) == []
    r.bins = [{"label": "Blue bin", "category": "recycling"}, {"label": "Garden waste", "category": "garden"}]
    r.collection_date = _d("1230")
    db.commit()
    jobs.check_everyone(db, date(2026, 12, 26))
    assert "Garden waste on Wed 30 Dec" in _soon(db)[0]["who"][0] and "Blue bin" not in _soon(db)[0]["who"][0]


def test_so_does_a_page_nobody_has_read(client, db, monkeypatch, slack):  # noqa: F811
    _calendar(monkeypatch, {"recycling": "1217 1224 1231 0107"}), _page(monkeypatch, None)
    monkeypatch.setattr(jobs, "read_pages", lambda db: {})
    if C.holidays.pages(GSS, {}):
        pytest.skip("Hackney's page is in the folder")
    _booked(db, client, on="1231")
    jobs.check_everyone(db, date(2026, 12, 26))
    assert _soon(db)[0]["lines"] == ["Hackney: nobody has read its Christmas page yet."]


def test_once_somebody_has_looked_and_says_how_they_know_its_settled(db, in_doubt, monkeypatch, xmas):  # noqa: F811
    from app.services import xmas_lists

    monkeypatch.setattr(xmas_lists, "_today", lambda: date(2026, 12, 26))
    last4 = in_doubt[0].phone_e164[-4:]
    jobs.check_everyone(db, date(2026, 12, 26))
    assert "say how you know" in " ".join(ops.checked(db, [last4])) and _soon(db)
    assert "stands for Mon 28 Dec" in " ".join(ops.checked(db, [last4, "its", "checker", "gives", "mon", "28", "dec"]))
    jobs.check_everyone(db, date(2026, 12, 26))
    assert _soon(db) == []
    _calendar(monkeypatch, {"recycling": "1229"})  # the council now says something else: a new question
    monkeypatch.setattr(C, "check", lambda *a, **k: C.Verdict(C.UNSURE, ["Blue bin: ?"], about={"Blue bin"}))
    in_doubt[1].collection_date = _d("1229")
    db.commit()
    jobs.check_everyone(db, date(2026, 12, 26))
    assert len(_soon(db)) == 1


# ---- as it goes ---------------------------------------------------------------------------------

def _said(db):
    db.expire_all()
    return [o.body.splitlines()[0] for o in db.scalars(select(Outbox).where(Outbox.kind == "reminder"))]


def test_a_reminder_nobody_could_confirm_says_so(db, in_doubt, monkeypatch):
    monkeypatch.setattr(doubts, "nobody_knows", nobody_knows)
    asked = []
    real = reminders.send_template_batch
    monkeypatch.setattr(reminders, "send_template_batch", lambda db, t, jobs, **k: asked.extend(jobs) or real(db, t, jobs, **k))
    assert reminders.dispatch_due(db, EVENING + timedelta(seconds=20)) == 1
    day = "Mon 28 Dec, not confirmed: your council may have changed it for Christmas"
    assert f"({day})." in _said(db)[0] and asked[0][1][2] == day  # the template's third blank, so no new approval


@pytest.mark.parametrize("why", ["looked into", "after Christmas", "the check broke"])
def test_otherwise_it_goes_as_it_always_has(db, in_doubt, monkeypatch, why):
    u, r = in_doubt
    now = EVENING
    if why == "looked into":
        doubts.stands(db, u, C.bins_of(db, u), THE_DAY, "its checker gives mon 28 dec")
    if why == "after Christmas":
        now = datetime(2027, 1, 12, 16, 0, tzinfo=timezone.utc)
        r.collection_date, r.send_at = date(2027, 1, 13), now
        db.commit()
    if why == "the check broke":
        monkeypatch.setattr(C, "check", lambda *a: 1 / 0)
    monkeypatch.setattr(doubts, "nobody_knows", nobody_knows)
    assert reminders.dispatch_due(db, now + timedelta(seconds=20)) == 1
    assert "confirmed" not in _said(db)[0]


# ---- a doubt that only looked settled ----------------------------------------------------------

@pytest.mark.parametrize("today", ["1223", "1224", "1230"])
def test_wrong_days_dont_turn_right_at_midnight(today):
    """Cotswold, 24 Dec 2026: Friday's bins, brought forward to Thu 24 Dec, and we'd counted on from the Thursday.
    They had nothing from before Christmas, so once the 24th had gone the rest passed for a Thursday round."""
    ours, right = "1224 1231 0107 0114", "1224 0102 0108 0115"
    look = lambda days: C.check([C.Bin("Food", "food", {_d(x) for x in days.split()})], "E07000079", _d(today))
    assert look(ours).state == C.DIFFERS and look(ours).about == {"Food"}
    assert look(right).sure and not look(right).about
