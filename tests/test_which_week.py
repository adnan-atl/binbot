"""Which week a fortnightly bin is on comes from the council's own dates, never from today's. 23 Dec 2026,
Windsor: garden waste was next on Tue 19 Jan, four weeks off, so the site had no week to send with "Mondays,
fortnightly" and we told them Mon 28 Dec."""
from datetime import date, timedelta

import pytest

from app.adapters.base import RawCollection
from app.models import User
from app.services import schedule, typed
from app.services.holidays import council_moves
from app.services.schedule import usual_for, week_of

WINDSOR, TODAY = "E06000040", date(2026, 12, 23)


def test_windsors_garden_bin():
    assert usual_for(WINDSOR, "garden", date(2027, 1, 19)) == {date(2027, 1, 18), date(2027, 1, 19)}
    assert week_of(WINDSOR, "garden", [date(2027, 1, 19)], ["MON"], TODAY) == date(2027, 1, 18)


def test_windsors_garden_bin_moves_with_the_rest_once_its_back():
    # Its calendar has a Monday home's on Tue 19 Jan and a Tuesday home's on Thu 14 Jan, as its table says.
    # A Thursday home that typed its days in was down for Thu 21 Jan, a day early.
    moves = council_moves(WINDSOR, "garden")
    assert moves["2027-01-11"] is None  # still off
    assert [moves[d] for d in ("2027-01-12", "2027-01-18", "2027-01-21")] == ["2027-01-14", "2027-01-19", "2027-01-22"]


def test_a_day_moved_into_the_next_week_still_belongs_to_its_own():
    # Thu 31 Dec goes on Tue 5 Jan, Thu 14 Jan on Sat 16: the weeks of 28 Dec and 11 Jan
    dates = [date(2027, 1, 5), date(2027, 1, 16)]
    assert week_of(WINDSOR, "general", dates, ["THU"], TODAY) == date(2026, 12, 28)
    assert week_of(WINDSOR, "general", dates, (), TODAY) == date(2026, 12, 28)


def test_dates_that_dont_say_arent_guessed_from():
    assert week_of(WINDSOR, "general", [], ["MON"], TODAY) is None
    assert week_of(WINDSOR, "general", [date(2027, 1, 5)], (), TODAY) is None  # a Tuesday, or Thursday's moved


def _garden(client, db, monkeypatch, weeks_off, **says):
    first = date.today() + timedelta(days=1 + (0 - date.today().weekday() - 1) % 7) + timedelta(weeks=weeks_off)
    assert first.weekday() == 0
    monkeypatch.setattr(schedule, "fetch_collections", lambda council, prop: [RawCollection("Garden waste", first)])
    r = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": "10000002"}).json()
    [b] = r["bins"]
    out = client.put(f"/api/users/{r['user_id']}/bins", json={"removed": [], "bins": [
        {"setting_id": b["setting_id"], "label": b["label"], "category": b["category"], "days": ["MON"],
         "frequency": "fortnightly", **says}]})
    assert out.status_code == 200, out.text
    return first, b, out.json()[0], db.get(User, r["user_id"])


@pytest.mark.parametrize("weeks_off", [2, 3])
def test_a_next_date_weeks_off_sets_the_week(client, db, monkeypatch, weeks_off):
    first, shown, saved, _ = _garden(client, db, monkeypatch, weeks_off)
    assert shown["anchor"] == saved["anchor"] == first.isoformat()
    assert first.isoformat() in saved["upcoming"]
    assert (first - timedelta(weeks=1)).isoformat() not in saved["upcoming"]


def test_the_week_they_picked_wins(client, db, monkeypatch):
    mine = (date.today() - timedelta(days=date.today().weekday())).isoformat()
    _, _, saved, _ = _garden(client, db, monkeypatch, 3, anchor=mine)
    assert saved["anchor"] == mine


def test_no_week_at_all_is_said_on_the_board(client, db, monkeypatch):
    _, _, _, user = _garden(client, db, monkeypatch, 3)
    s = user.bin_settings[0]
    s.override_rule = {**s.override_rule, "anchor": None}
    db.commit()
    got = typed.look(db, user)
    assert got.state != typed.AGREES
