"""Days people typed in, held against the council's own (services/typed.py)."""
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.adapters.base import AdapterError
from app.models import BinType, ChangeLog, CollectionEvent, Council, CouncilStatus, Outbox, Snapshot, User
from app.services import jobs, typed
from app.tools import ops
from tests.test_inbox import _on

TODAY = date(2026, 12, 23)


def days(*ds):
    return {date.fromisoformat(d) for d in ds}


def weekly(day):
    return {"days": [day], "frequency": "weekly", "anchor": None}


def fortnightly(day, anchor):
    return {"days": [day], "frequency": "fortnightly", "anchor": anchor}


# ---- one bin -----------------------------------------------------------------------------------

def test_norwich_mondays_that_were_wednesdays():
    moves = {"2026-12-28": "2026-12-30", "2026-12-30": "2027-01-02", "2027-01-04": "2027-01-06",
             "2027-01-06": "2027-01-08", "2027-01-11": "2027-01-12", "2027-01-13": "2027-01-14"}
    council = days("2027-01-02", "2027-01-08", "2027-01-14", "2027-01-20")
    got = typed.compare("Recycling", weekly("MON"), moves, council, TODAY)
    assert got.state == typed.DIFFERS and "Sat 2 Jan" in got.why[0] and "Wed 30 Dec" in got.why[0]
    assert typed.compare("Recycling", weekly("WED"), moves, council, TODAY).state == typed.AGREES


def test_the_wrong_week_is_a_mistake_too():
    council = days("2027-01-05", "2027-01-19")
    assert typed.compare("Rubbish", fortnightly("TUE", "2026-12-22"), {}, council, TODAY).state == typed.AGREES
    assert typed.compare("Rubbish", fortnightly("TUE", "2026-12-15"), {}, council, TODAY).state == typed.DIFFERS
    assert typed.compare("Rubbish", weekly("TUE"), {}, council, TODAY).state == typed.DIFFERS
    # Every four weeks when it goes every two: they'd miss one
    assert typed.compare("Rubbish", {**fortnightly("TUE", "2027-01-05"), "frequency": "four_weekly"}, {}, council,
                         TODAY).state == typed.DIFFERS


def test_a_council_that_only_gives_the_next_date():
    assert typed.compare("Food", weekly("WED"), {}, days("2026-12-30"), TODAY).state == typed.AGREES
    assert typed.compare("Food", weekly("TUE"), {}, days("2026-12-30"), TODAY).state == typed.DIFFERS
    # That date's just gone and the next isn't up: the day it went still counts
    assert typed.compare("Food", weekly("WED"), {}, days("2026-12-23"), TODAY).state == typed.AGREES
    assert typed.compare("Food", weekly("TUE"), {}, days("2026-12-23"), TODAY).state == typed.DIFFERS
    assert typed.compare("Food", weekly("TUE"), {}, set(), TODAY).state == typed.NOTHING


def test_christmas_left_out_of_the_councils_calendar_isnt_a_typing_mistake():
    moves = {"2026-12-25": "2026-12-28", "2027-01-01": "2027-01-02"}
    for council in (days("2026-12-25", "2027-01-01", "2027-01-08"), days("2026-12-28", "2027-01-02", "2027-01-08")):
        assert typed.compare("Rubbish", weekly("FRI"), moves, council, TODAY).state == typed.AGREES


def test_a_paused_garden_bin_and_somebody_elses_paper_bin():
    paused = {"2026-12-31": None}
    assert typed.compare("Garden", fortnightly("THU", "2026-12-31"), paused, days("2027-01-14"), TODAY).state == typed.AGREES
    both = days("2026-12-29", "2027-01-05", "2027-01-12")  # paper one week, glass the next
    rule = fortnightly("TUE", "2027-01-05")
    assert typed.compare("Glass", rule, {}, both, TODAY, only_one=False).state == typed.AGREES
    assert typed.compare("Glass", rule, {}, both, TODAY).state == typed.DIFFERS


# ---- people ------------------------------------------------------------------------------------

@pytest.fixture
def home(client, db, monkeypatch):
    """Somebody whose council wasn't answering, so they typed in Mondays. Later its calendar turns up."""
    uid = _on(client)
    bins = client.get(f"/api/users/{uid}/bins").json()
    r = client.put(f"/api/users/{uid}/bins", json={
        "removed": [b["setting_id"] for b in bins],
        "bins": [{"label": "General waste", "category": "general", "days": ["MON"], "frequency": "weekly"}]})
    assert r.status_code == 200, r.text
    db.expire_all()
    db.execute(delete(CollectionEvent)), db.execute(delete(Snapshot))
    db.commit()
    return db.get(User, uid)


def council_says(db, user, weekday, source="council", label="Rubbish"):
    db.execute(delete(CollectionEvent))
    c = user.property.council
    snap = Snapshot(round_key=user.property.round_key, council_id=c.id, source=source, content_hash="", raw={})
    bt = db.scalar(select(BinType).where(BinType.council_label == label)) or BinType(
        council_id=c.id, council_label=label, category="general")
    db.add_all([snap, bt])
    db.flush()
    first = date.today() + timedelta(days=1)
    first += timedelta(days=(weekday - first.weekday()) % 7)
    db.add_all([CollectionEvent(round_key=user.property.round_key, bin_type_id=bt.id, snapshot_id=snap.id,
                                date=first + timedelta(days=7 * i)) for i in range(4)])
    db.commit()


def open_typed(db):
    db.expire_all()
    return {r.scope_id: r.diff for r in jobs.open_jobs(db, "typed")}


def test_a_different_day_is_a_job_until_it_isnt_and_nobody_is_told(db, home):
    rule, sent = dict(home.bin_settings[0].override_rule), len(db.scalars(select(Outbox)).all())
    council_says(db, home, 2)
    assert typed.check(db)[typed.DIFFERS] == 1
    [(key, job)] = open_typed(db).items()
    assert key == f"typed:{home.property.council.gss_code}" and job["who"] == ["…0123 · Elm Road, E8"]
    assert home.bin_settings[0].override_rule == rule and len(db.scalars(select(Outbox)).all()) == sent
    council_says(db, home, 0)
    typed.check(db)
    assert open_typed(db) == {}


def test_our_own_guesses_confirm_nothing(db, home):
    council_says(db, home, 0, source="projected")
    assert typed.look(db, home).state == typed.NOTHING
    typed.check(db)
    assert list(open_typed(db)) == ["typed:unchecked"]


def test_looked_into_stays_off_until_they_change_it(db, home):
    council_says(db, home, 2)
    typed.check(db)
    assert "noted" in " ".join(ops.checked(db, ["0123"]))
    typed.check(db)
    assert open_typed(db) == {} and "looked into" in " ".join(ops.typed_in(db, []))
    s = home.bin_settings[0]
    s.override_rule = {**s.override_rule, "days": ["FRI"]}
    db.commit()
    typed.check(db)
    assert len(open_typed(db)) == 1


@pytest.mark.parametrize("asked", ["", "3", "23", "9999", "+447700900123"])
def test_checked_needs_exactly_one_person(db, home, asked):
    assert "nothing was noted" in " ".join(ops.checked(db, [asked]))
    assert not db.scalar(select(ChangeLog).where(ChangeLog.kind == typed.CHECKED))


def test_a_neighbours_calendar_is_asked_for_once_a_week(db, home, monkeypatch):
    asked = []
    monkeypatch.setattr(typed, "rescue_round", lambda db, prop, wide: asked.append(prop.id))
    for error, times in (("ReadTimeout: timed out", 0), ("adapter returned no collections", 1), ("adapter returned no collections", 1)):
        db.add(Snapshot(round_key=home.property.round_key, council_id=home.property.council_id, source="council",
                        content_hash="", raw={}, ok=False, error=error))
        db.commit()
        typed.check(db)
        assert len(asked) == times
    [job] = open_typed(db).values()
    assert "its lookup hasn't found their home" in job["who"][0]


def test_a_council_with_no_lookup_is_said_plainly(db, home, monkeypatch):
    council = db.scalar(select(Council))
    council.status = CouncilStatus.unsupported
    db.commit()
    monkeypatch.setattr(typed, "get_or_create_council", lambda *a: council)
    monkeypatch.setattr(typed, "exact_home", lambda *a: pytest.fail("nothing to ask it with"))
    typed.check(db)
    [job] = open_typed(db).values()
    assert job["who"][0].endswith(": we have no lookup for it")


def test_one_that_breaks_doesnt_stop_the_rest(db, home, monkeypatch):
    def boom(*a):
        raise AdapterError("no")
    monkeypatch.setattr(typed, "find_calendar", boom)
    assert typed.check(db)[typed.NOTHING] == 1


def test_christmas_moves_still_reach_typed_days(db, home):
    """moves_for was taken out of resident_dates: the dates it gives are the same."""
    from app.services.schedule import resident_dates

    ds = resident_dates(db, home.property, home.bin_settings[0], date(2027, 2, 1), 21)
    assert ds == [date(2027, 2, 1), date(2027, 2, 8), date(2027, 2, 15), date(2027, 2, 22)]


