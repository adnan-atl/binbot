"""Dates we work out ourselves when a council hasn't said yet, over Christmas. On 23 Dec 2026 two new
homes in Cotswold had one date each, Thu 24 Dec: Friday's bins, brought forward. We counted on from the
Thursday and booked reminders for Thu 31 Dec and Thu 7 Jan. Their bins go on Sat 2 Jan and Fri 8 Jan."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models import CollectionEvent, Reminder, Snapshot
from app.services import holidays, jobs, put_right, schedule, xmas_check, xmas_lists
from app.services.profiles import CouncilProfile, Stream
from app.services.reminders import top_up_reminders
from tests.test_lists_by_page import PAGE, _d, _page
from tests.test_lookups_that_leave_christmas_out import EVE, _home, _stored

CHANGES = holidays.CHANGES  # the real weeks, before conftest takes Christmas away
A_DAY_EARLY = {**PAGE, "timetable": "a_day_early", "moves": {}}
A_DAY_LATER = {**PAGE, "timetable": "a_day_later", "moves": {}}
JUST_CHECK_YOUR_CALENDAR = {k: v for k, v in PAGE.items() if k not in ("moves", "timetable")} | {"calendar": True}


@pytest.fixture(autouse=True)
def _christmas(monkeypatch, _no_christmas_weeks):
    monkeypatch.setattr(holidays, "CHANGES", CHANGES)


def _goes_out(monkeypatch, every):
    monkeypatch.setattr(schedule, "profile_for", lambda gss, on=None: CouncilProfile(
        effective_from=date(2024, 1, 1), source="test", streams=(Stream("general", "rubbish", every),)))


def _shows_its_changes(monkeypatch, does=True):
    monkeypatch.setattr(xmas_lists, "shows_its_moves", lambda db, council: does)


def _carried_on(client, db, dates, today=EVE, **kw):
    u, key, _ = _home(client, db, [_d(x) for x in dates.split()], **kw)
    schedule.project_round(db, u.property, today)
    db.commit()
    return " ".join(f"{d:%m%d}" for d in sorted(_stored(db, key)) if d > today)


@pytest.mark.parametrize("every,page,has,goes", [
    (7, A_DAY_EARLY, "1224", "1224 0102 0108 0115"),       # Cotswold's food: Friday's, so New Year's is on the Saturday
    (14, A_DAY_EARLY, "1224", "1224 0108"),                # and its rubbish
    (7, A_DAY_EARLY, "1217 1223", "1231 0107 0114"),       # the Thursday round next door, put forward to the Wednesday
    (7, A_DAY_EARLY, "0102", "0102 0108 0115"),            # joined in New Year week
    (7, A_DAY_LATER, "1211 1218 1228", "1228 0104 0109 0115"),  # Fridays again, going the other way
    (7, A_DAY_LATER, "1214 1221 1229", "1229 0105 0111 0118"),  # and Mondays, a day late two weeks running
])
def test_the_next_ones_are_counted_from_the_usual_day(client, db, monkeypatch, every, page, has, goes):
    _page(monkeypatch, page)
    _goes_out(monkeypatch, every)
    _shows_its_changes(monkeypatch)
    assert _carried_on(client, db, has) == goes


def test_a_day_that_could_be_either_rounds_isnt_guessed(client, db, monkeypatch):
    """Thu 24 Dec, from a lookup nobody has seen a Christmas change in: Friday's bins brought forward, or
    Thursday's that nobody has moved. Mon 28 Dec, where Friday's go and Monday's stay put, the same."""
    _goes_out(monkeypatch, 7)
    _shows_its_changes(monkeypatch, False)
    _page(monkeypatch, A_DAY_EARLY)
    assert _carried_on(client, db, "1224") == "1224"


def test_nor_is_one_the_page_only_moves_things_to(client, db, monkeypatch):
    _goes_out(monkeypatch, 7)
    _shows_its_changes(monkeypatch)
    _page(monkeypatch, {**PAGE, "moves": {"2026-12-25": "2026-12-28"}})
    assert _carried_on(client, db, "1228") == "1228"


def test_unless_we_noted_the_day_it_moved_from(client, db, monkeypatch):
    _goes_out(monkeypatch, 7)
    _page(monkeypatch, {**PAGE, "moves": {"2026-12-25": "2026-12-28"}})
    assert _carried_on(client, db, "1228", moved_from={_d("1228"): _d("1225")}) == "1228 0101 0108 0115"


@pytest.mark.parametrize("page", [JUST_CHECK_YOUR_CALENDAR, None])
def test_a_council_whose_page_gives_no_days_isnt_carried_on_until_its_back_to_normal(client, db, monkeypatch, page):
    """South Gloucestershire: food every Thursday, down for Thu 31 Dec by our sums, and the black bin the
    council had given a day for was on Sat 2 Jan."""
    if page:
        _page(monkeypatch, page)
    assert _carried_on(client, db, "1210 1217 1224") == "1224"
    assert _carried_on(client, db, "1210 1217 1224", today=date(2027, 1, 10)) == "0114 0121 0128 0204"


def test_garden_waste_needs_the_page_to_mention_it(client, db, monkeypatch):
    _page(monkeypatch, A_DAY_EARLY)
    assert not holidays.says_when(PAGE["code"], "Garden waste", "garden", _d("1231"))
    assert holidays.says_when(PAGE["code"], "Garden waste", "garden", _d("1217"))
    assert holidays.says_when(PAGE["code"], "Food waste", "food", _d("1231"))


# ---- what's already booked ---------------------------------------------------------------------

def _booked(db, u):
    db.expire_all()
    return {r.collection_date for r in db.scalars(select(Reminder).where(Reminder.user_id == u.id)) if r.bins}


def _ours(db, u, key, *dates, booked=True):
    """Carried on by us, before this was put right, and any reminders booked for them."""
    snap = Snapshot(round_key=key, council_id=u.property.council_id, source="projected", adapter_version="t", content_hash="", raw={})
    db.add(snap)
    db.flush()
    bt = db.scalar(select(CollectionEvent.bin_type_id).where(CollectionEvent.round_key == key))
    for d in dates:
        db.add(CollectionEvent(round_key=key, bin_type_id=bt, date=d, snapshot_id=snap.id))
    db.commit()
    if booked:
        top_up_reminders(db)
        assert set(dates) <= _booked(db, u)


def _next(weekday, after):
    return after + timedelta(days=(weekday - after.weekday()) % 7 or 7)


def test_reminders_booked_on_the_wrong_day_move_to_the_right_one(client, db, monkeypatch):
    today, week = date.today(), timedelta(days=7)
    early = _next(3, today + timedelta(days=2))  # a Thursday, with Friday's bins on it
    friday = early + timedelta(days=1)
    moves = {friday: early, early: early - timedelta(days=1), friday + week: friday + week + timedelta(days=1)}
    _page(monkeypatch, {**PAGE, "moves": {a.isoformat(): b.isoformat() for a, b in moves.items()}})
    _goes_out(monkeypatch, 7)
    _shows_its_changes(monkeypatch)
    u, key, _ = _home(client, db, [early])
    _ours(db, u, key, early + week, early + 2 * week, early + 3 * week)
    put_right.follow_pages(db)
    top_up_reminders(db)
    assert _booked(db, u) >= {early, friday + week + timedelta(days=1), friday + 2 * week}
    assert not _booked(db, u) & {early + week, early + 2 * week, early + 3 * week}
    assert put_right.redo_worked_out(db) == 0  # settled


def test_reminders_booked_on_a_guess_come_off(client, db, monkeypatch):
    today, week = date.today(), timedelta(days=7)
    first = _next(3, today + timedelta(days=2))
    _page(monkeypatch, JUST_CHECK_YOUR_CALENDAR)
    monkeypatch.setattr(holidays, "CHANGES", (first + timedelta(days=1), first + timedelta(days=16)))
    u, key, _ = _home(client, db, [first - 2 * week, first - week, first])
    _ours(db, u, key, first + week, first + 2 * week, first + 3 * week)
    put_right.follow_pages(db)
    top_up_reminders(db)
    assert first in _booked(db, u) and not {d for d in _booked(db, u) if d > first}
    assert max(_stored(db, key)) == first


# ---- what the board says -----------------------------------------------------------------------

@pytest.mark.parametrize("ours,theirs,says", [
    ("1231", "1224", "Hackney: dates we worked out ourselves don't fit its Christmas page"),
    ("1231", "1210 1217 1224", "Hackney: its calendar and its Christmas page disagree"),
])
def test_the_board_says_whose_dates_are_out(client, db, monkeypatch, ours, theirs, says):
    """It blamed Cotswold's calendar for dates that were ours, and two reminders that were right were
    nearly taken back on the strength of it."""
    _page(monkeypatch, A_DAY_EARLY)
    _shows_its_changes(monkeypatch)
    u, key, _ = _home(client, db, [_d(x) for x in theirs.split()])
    _ours(db, u, key, *[_d(x) for x in ours.split()], booked=False)
    everything = xmas_check.Bin("Black bin", "general", {_d(x) for x in f"{theirs} {ours}".split()})
    monkeypatch.setattr(xmas_check, "bins_of", lambda db, user: [everything])
    jobs.check_everyone(db, EVE)
    assert [r.diff["title"] for r in jobs.open_jobs(db, "dates")] == [says]
