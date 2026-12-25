"""Some councils' lookups know nothing about Christmas. On 23 Dec 2026 two homes in Hammersmith were
booked for Christmas Day: its lookup only says "Fridays", and every night it put back the days we had
moved by hand. Their own Christmas page says where those bins go, so it's applied to what they say."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.adapters.base import RawCollection
from app.models import BinCategory, ChangeLog, CollectionEvent, Outbox, Reminder, Snapshot, User, UserBinSetting
from app.services import holidays, put_right, schedule
from app.services.reminders import top_up_reminders
from app.services.xmas_check import DIFFERS, OK, SO_FAR, Bin, check
from tests.test_lists_by_page import GSS, PAGE, _d, _page
from tests.test_xmas_check import HOMES, TODAY, _bins

HAMMERSMITH, WESTMINSTER, ROCHFORD, CHICHESTER, CORNWALL, CHELTENHAM = (
    "E09000013", "E09000033", "E07000075", "E07000225", "E06000052", "E07000078")
EVE = date(2026, 12, 23)


def _days(gss, dates, today=EVE, bin="Refuse"):
    """What a lookup that gives these dates comes out as."""
    found = holidays.lookup_moves(gss, [RawCollection(bin, _d(x)) for x in dates.split()], today)
    return " ".join(sorted(f"{i.date:%y%m%d}" for i in found)).replace(" 26", " ").replace(" 27", " ")[2:]


@pytest.mark.parametrize("lookup,today,goes", [
    ("1225", "1223", "1227"),       # Fridays
    ("1226", "1223", "1227"),       # Saturdays
    ("1228", "1223", "1228"),       # everyone else as usual
    ("0101", "1226", "1227 0102"),  # Boxing Day: it's on to the next one, and Sunday's is still to come
    ("0101", "1228", "0102"),
    ("0108", "0103", "0108"),
])
def test_hammersmith_only_names_the_day(lookup, today, goes):
    assert _days(HAMMERSMITH, lookup, _d(today)) == goes


def test_westminster_only_makes_up_a_day_for_homes_with_one_a_week():
    assert _days(WESTMINSTER, "1225 0101", bin="Recycling Collection") == "1226 0101"
    assert _days(WESTMINSTER, "1225 1229 0101 0105", bin="Recycling Collection") == "1229 0101 0105"
    assert _days(WESTMINSTER, "1225 1229 0101 0105", bin="Residential rubbish") == "1229 0101 0105"
    twice = Bin("Recycling Collection", "recycling", {_d(x) for x in "1215 1218 1222 1229 0101 0105".split()})
    assert check([twice], WESTMINSTER, EVE).state in (OK, SO_FAR)


def test_rochford_says_its_lookup_has_the_changes_in_and_it_doesnt():
    thursdays = "1231 0114 0128"
    assert _days(ROCHFORD, thursdays) == "0102 0114 0128"
    assert _days(ROCHFORD, "1229 0105 0112 0119", bin="Food Waste") == "1230 0106 0112 0119"
    assert _days(ROCHFORD, "0105 0119 0202", bin="Garden Waste") == "0119 0202"  # none until 9 January
    # Once it does have them in, nothing moves twice. Friday's go on Monday 28 Dec, and Monday's on the 29th
    assert _days(ROCHFORD, "1228 0104 0109 0115", bin="Food Waste") == "1228 0104 0109 0115"
    assert _days(ROCHFORD, "0102 0114 0128") == "0102 0114 0128"


def test_cheltenham_counts_garden_waste_in_fortnights_through_its_break():
    """None from 19 Dec to 17 Jan, and its lookup had Thu 7 Jan. Its other bins come with the changes in."""
    assert _days(CHELTENHAM, "1223 0107 0121 0204", bin="Garden Waste Bin") == "0121 0204"
    assert _days(CHELTENHAM, "1223 0107 0121", bin="Refuse Bin") == "1223 0107 0121"
    assert _days(CHELTENHAM, "1231 0107 0114", _d("1228"), bin="Food Waste Bin") == "1231 0107 0114"
    assert _days(CHELTENHAM, "0102 0115 0129", bin="Recycling Bin") == "0102 0115 0129"
    garden = Bin("Garden Waste Bin", "garden", {_d(x) for x in "1223 0107 0121 0204 0218".split()})
    assert check([garden], CHELTENHAM, EVE).state == DIFFERS
    garden.dates.discard(_d("0107"))
    assert check([garden], CHELTENHAM, EVE).state == OK


def test_maldons_garden_bin_is_only_called_green():
    """24 Dec 2026: its page stops garden waste until the week of 11 January, but for Christmas Day's, and its
    lookup had it down for Thu 7 Jan next to a refuse bin that's right. The lookup says "Green", nothing more."""
    maldon = "E07000074"
    for green in ("Green", "Green bin"):
        assert _days(maldon, "1224 0107 0121", _d("1224"), bin=green) == "1224 0121"
    assert _days(maldon, "1224 0107 0121", _d("1224"), bin="Refuse") == "1224 0107 0121"
    assert _days(maldon, "0102 0114", _d("1224"), bin="Recycling") == "0102 0114"
    assert _days(maldon, "1225 0108 0122", _d("1224"), bin="Green bin") == "1229 0122"


def test_any_home_still_down_for_christmas_day_gets_what_its_councils_page_says():
    assert "lookup" not in holidays._table()[CHICHESTER]
    assert _days(CHICHESTER, "1225 0108 0122") == "1228 0109 0122"
    assert _days(CHICHESTER, "0101 0108 0115", _d("1226")) == "1228 0104 0109 0115"
    assert _days(CHICHESTER, "1229 0112 0126") == "1229 0112 0126"  # nothing here says it's been left out
    # One of its bins on Christmas Day tells us about the rest
    both = [RawCollection("Refuse", _d("1225")), RawCollection("Recycling", _d("0108")), RawCollection("Recycling", _d("0122"))]
    assert [(i.label, i.date, i.usual) for i in holidays.lookup_moves(CHICHESTER, both, EVE)] == [
        ("Refuse", _d("1228"), _d("1225")), ("Recycling", _d("0109"), _d("0108")), ("Recycling", _d("0122"), None)]


def test_a_stop_every_area_shares_counts_even_when_we_cant_tell_the_area():
    """25 Dec 2026: North Northamptonshire's page has a timetable for each area, and no garden waste in any
    of them until 4 January. A home there had it on Tue 29 Dec, next to recycling that's right."""
    north = "E06000061"
    assert _days(north, "1229 0113 0127", _d("1225"), bin="Garden waste") == "0113 0127"
    assert _days(north, "1229 0113 0127", _d("1225"), bin="Recycling") == "1229 0113 0127"
    assert _days(north, "0101 0106 0120", _d("1225"), bin="General") == "0101 0106 0120"
    page = holidays.same_everywhere(north)
    assert holidays.left_out(page, [("garden", {_d("1229"), _d("0113")}, set()), ("recycling", {_d("1229")}, set())],
                             _d("1225")) == [{_d("1229"): None}, {}]


def test_areas_that_stop_on_different_days_share_nothing(monkeypatch):
    areas = {a: {"timetable": "a_day_later", "categories": {"garden": {"paused": ["2026-12-21", end]}}}
             for a, end in (("North", "2027-01-03"), ("South", "2027-01-10"))}
    page = {"code": "E07000999", "council": "Split", "checked": "2026-12-25, split.gov.uk", "areas": areas}
    monkeypatch.setattr(holidays, "_table", lambda: {"E07000999": {**page, "lookup": ["garden"]}})
    assert holidays.same_everywhere("E07000999") is None
    areas["South"] = areas["North"]
    assert holidays.same_everywhere("E07000999").beats_lookup("garden")
    monkeypatch.setattr(holidays, "_table", lambda: {"E07000999": page})
    assert holidays.same_everywhere("E07000999") is None  # nobody has seen its lookup leave it out


def test_garden_waste_the_week_its_back_is_left_where_the_lookup_has_it():
    """New Forest: none from 21 Dec to 1 Jan. Is Thu 7 Jan's a day late like the rest, or back to normal?"""
    page = holidays.Page({**holidays._table()["E07000091"], "lookup": True}, "E07000091")
    garden, bins = {_d("1210"), _d("0107"), _d("0121")}, {_d("1231"), _d("0107"), _d("0114")}
    assert holidays.left_out(page, [("garden", garden, set()), ("general", bins, set())], EVE) == [
        {}, {_d("1231"): _d("0102"), _d("0107"): _d("0108")}]


def test_new_years_day_can_be_a_day_something_moved_to():
    assert _days(CORNWALL, "0101 0107 0114", _d("1229")) == "0101 0107 0114"  # Thursday 31 Dec's, a day late
    assert _days(CORNWALL, "1225 0101 0108 0115") == "1228 0102 0108 0115"


def test_a_page_that_isnt_for_the_whole_council_or_isnt_there_changes_nothing():
    split = next(g for g, e in holidays._table().items() if e.get("areas"))
    for gss in (split, "E07000999", None):
        assert _days(gss, "1225 0101 0108") == "1225 0101 0108"


@pytest.mark.parametrize("home", HOMES, ids=[h["name"] for h in HOMES])
def test_real_calendars_that_were_right_stay_as_they_are(home):
    """From 22 Dec 2026, one home a council. The wrong ones come out agreeing with the page."""
    was, found = _bins(home), holidays.pages(home["council"])
    if len(found) != 1:
        return
    now = holidays.left_out(found[0], [(found[0].kind(b.label, b.category), {d for d in b.dates if d > TODAY},
                                        {d for d in b.dates if d <= TODAY}) for b in was], TODAY)
    bins = [Bin(b.label, b.category, {w.get(d, d) for d in b.dates} - {None}) for b, w in zip(was, now)]
    assert not any(now) or home["state"] == "differs"
    assert not any(now) or check(bins, home["council"], TODAY, shows=home["shows"]).sure


# ---- what's already stored ---------------------------------------------------------------------

def _home(client, db, dates, label="Black bin", source="council", moved_from=None):
    """Somebody signed up, with these days for one bin on their round and nothing else."""
    from tests.test_inbox import _on

    uid = _on(client)
    db.expire_all()
    u = db.get(User, uid)
    key = u.property.round_key
    for e in db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == key)):
        db.delete(e)
    bt = schedule.get_or_create_bin_type(db, u.property.council, label)
    snap = Snapshot(round_key=key, council_id=u.property.council_id, source=source, adapter_version="t", content_hash="x", raw={})
    db.add(snap)
    db.flush()
    for d in dates:
        db.add(CollectionEvent(round_key=key, bin_type_id=bt.id, date=d, snapshot_id=snap.id,
                               moved_from=(moved_from or {}).get(d)))
    for s in u.bin_settings:
        s.enabled = False
    db.add(UserBinSetting(user_id=uid, bin_type_id=bt.id, label=label, category=BinCategory.general, enabled=True))
    db.commit()
    return u, key, snap


def _stored(db, key):
    db.expire_all()
    return {e.date: e.moved_from for e in db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == key))}


def test_a_stored_calendar_is_put_right_once_and_its_reminder_follows(client, db, monkeypatch):
    today = date.today()
    shut, to = today + timedelta(days=9), today + timedelta(days=11)
    monkeypatch.setattr(holidays, "CLOSED", (shut.isoformat(), "2030-01-01"))
    before, after = shut - timedelta(days=14), shut + timedelta(days=14)
    u, key, _ = _home(client, db, [before, shut, after])
    top_up_reminders(db)
    booked = lambda: {r.collection_date for r in db.scalars(select(Reminder).where(Reminder.user_id == u.id)) if r.bins}
    assert shut in booked()
    assert put_right.put_changes_in(db) == 0  # nobody has read the page
    _page(monkeypatch, {**PAGE, "moves": {shut.isoformat(): to.isoformat()}})
    assert put_right.put_changes_in(db) == 1 and put_right.put_changes_in(db) == 0
    assert _stored(db, key) == {before: None, to: shut, after: None}
    top_up_reminders(db)
    db.expire_all()
    assert to in booked() and shut not in booked()
    assert not [o for o in db.scalars(select(Outbox)) if o.kind == "change"]
    [row] = db.scalars(select(ChangeLog).where(ChangeLog.kind == schedule.LEFT_OUT))
    assert row.diff["moved"][0]["from"] == shut.isoformat() and row.diff["moved"][0]["to"] == to.isoformat()


def test_a_garden_bin_booked_in_the_middle_of_its_break_comes_off_and_the_rest_stay(client, db, monkeypatch):
    """Cheltenham: general waste and garden waste both booked for Thu 7 Jan. Nobody is messaged about it."""
    today = date.today()
    before, stopped, back = (today + timedelta(days=n) for n in (-14, 14, 28))
    _page(monkeypatch, {**PAGE, "moves": {}, "lookup": ["garden"], "categories": {
        "garden": {"paused": [today.isoformat(), (stopped + timedelta(days=5)).isoformat()]}}})
    u, key, snap = _home(client, db, [before, stopped, back])
    bt = schedule.get_or_create_bin_type(db, u.property.council, "Garden Waste Bin")
    for d in (before, stopped, back):
        db.add(CollectionEvent(round_key=key, bin_type_id=bt.id, date=d, snapshot_id=snap.id))
    db.add(UserBinSetting(user_id=u.id, bin_type_id=bt.id, label="Garden Waste Bin", category=BinCategory.garden, enabled=True))
    db.commit()
    top_up_reminders(db)

    def booked():
        db.expire_all()
        return {r.collection_date: sorted(b["label"] for b in r.bins)
                for r in db.scalars(select(Reminder).where(Reminder.user_id == u.id)) if r.collection_date in (stopped, back)}

    both = ["Black bin", "Garden Waste Bin"]
    assert booked() == {stopped: both, back: both}
    assert put_right.put_changes_in(db) == 1 and put_right.put_changes_in(db) == 0
    top_up_reminders(db)
    assert booked() == {stopped: ["Black bin"], back: both}
    assert not [o for o in db.scalars(select(Outbox)) if o.kind == "change"]


def test_a_stored_day_that_has_moved_already_stays_where_it_is(client, db, monkeypatch):
    """Fridays, a day late over Christmas, in a council whose Mondays then go on Tuesday."""
    _page(monkeypatch, {**PAGE, "timetable": "a_day_later", "moves": {}, "lookup": True})
    dates = [_d(x) for x in "1211 1218 1228 0104 0109 0115 0122".split()]
    _, key, _ = _home(client, db, dates)
    assert put_right.put_changes_in(db, EVE) == 0 and sorted(_stored(db, key)) == dates


def test_a_stored_calendar_with_the_usual_days_moves_as_one(client, db, monkeypatch):
    _page(monkeypatch, {**PAGE, "timetable": "a_day_later", "moves": {}})
    _, key, _ = _home(client, db, [_d(x) for x in "1211 1218 1225 0101 0108 0115".split()])
    assert put_right.put_changes_in(db, EVE) == 3
    assert _stored(db, key) == {_d("1211"): None, _d("1218"): None, _d("1228"): _d("1225"), _d("0104"): _d("0101"),
                                _d("0109"): _d("0108"), _d("0115"): None}


def test_a_bin_that_goes_out_twice_a_week_moves_once(client, db, monkeypatch):
    _page(monkeypatch, {**PAGE, "timetable": "a_day_later", "moves": {}})
    _, key, _ = _home(client, db, [_d(x) for x in "1211 1214 1218 1221 1225 1228 0111 0115".split()])  # Mondays and Fridays
    assert put_right.put_changes_in(db, EVE) == 2 and put_right.put_changes_in(db, EVE) == 0
    assert sorted(_stored(db, key)) == [_d(x) for x in "1211 1214 1218 1221 1228 1229 0111 0115".split()]


# ---- the next time we ask ----------------------------------------------------------------------

def _ask_again(db, u, monkeypatch, *dates):
    monkeypatch.setattr(schedule, "fetch_collections", lambda council, prop: holidays.lookup_moves(
        council.gss_code, [RawCollection("Black bin", d) for d in dates]))
    db.expire_all()
    return schedule.refresh_round(db, db.get(User, u.id).property).diff


@pytest.mark.parametrize("source", ["council", "projected"])
def test_the_day_after_a_lookup_has_forgotten_them_the_bins_are_still_coming(client, db, monkeypatch, source):
    """On Boxing Day it gives Fri 8 Jan and no more. Nobody is told Monday's bins moved to the 8th."""
    today = date.today()
    gone, to, after = today - timedelta(days=1), today + timedelta(days=2), today + timedelta(days=6)
    _page(monkeypatch, {**PAGE, "moves": {gone.isoformat(): to.isoformat()}})
    u, key, _ = _home(client, db, [to], source=source, moved_from={to: gone})
    diff = _ask_again(db, u, monkeypatch, after)
    assert sorted(_stored(db, key)) == [to, after]
    assert not diff["moved"] and not diff["removed"]


def test_a_lookup_that_goes_on_giving_the_usual_day_doesnt_bring_it_back(client, db, monkeypatch):
    today = date.today()
    usual, to, after = today + timedelta(days=5), today + timedelta(days=7), today + timedelta(days=19)
    _page(monkeypatch, {**PAGE, "moves": {usual.isoformat(): to.isoformat()}})
    u, key, _ = _home(client, db, [to], moved_from={to: usual})
    diff = _ask_again(db, u, monkeypatch, usual, after)
    assert sorted(_stored(db, key)) == [to, after] and not diff["moved"] and not diff["removed"]


def test_in_january_the_weeks_that_are_still_a_day_late_move_too(client, db, monkeypatch):
    """A lookup that gives one date at a time: 25 Dec gave it away, and by the time it says Fri 8 Jan
    nothing else does. Its round goes out on Fridays, so that's the usual day and it's the 9th."""
    _page(monkeypatch, {**PAGE, "timetable": "a_day_later", "moves": {}})
    u, key, snap = _home(client, db, [_d(x) for x in "1127 1211 1225".split()])
    assert put_right.put_changes_in(db, EVE) == 1
    bt = db.scalar(select(CollectionEvent.bin_type_id).where(CollectionEvent.round_key == key))
    db.add(CollectionEvent(round_key=key, bin_type_id=bt, date=_d("0108"), snapshot_id=db.scalar(select(Snapshot.id))))
    db.commit()
    assert put_right.put_changes_in(db, date(2026, 12, 29)) == 1
    assert _stored(db, key)[_d("0109")] == _d("0108") and _d("0108") not in _stored(db, key)


def test_people_are_told_which_day_became_which(client, db, monkeypatch):
    """A weekly bin the council moves itself. It used to be "Fri 1 Jan -> Mon 28 Dec", or not, by luck."""
    today = date.today()
    was = [today + timedelta(days=n) for n in (4, 11, 18)]
    now_ = [today + timedelta(days=n) for n in (7, 12, 19)]
    u, key, _ = _home(client, db, was)
    diff = _ask_again(db, u, monkeypatch, *now_)
    assert [(m["from"], m["to"]) for m in diff["moved"]] == [(a.isoformat(), b.isoformat()) for a, b in zip(was, now_)]
    assert not diff["added"] and not diff["removed"] and _stored(db, key) == dict(zip(now_, was))


def test_a_day_the_council_moves_itself_still_counts_as_moved(client, db, monkeypatch):
    today = date.today()
    was, now_, after = today + timedelta(days=5), today + timedelta(days=6), today + timedelta(days=19)
    _page(monkeypatch, {**PAGE, "moves": {was.isoformat(): now_.isoformat()}})
    u, key, _ = _home(client, db, [was, after])
    diff = _ask_again(db, u, monkeypatch, now_, after)
    assert _stored(db, key) == {now_: was, after: None} and diff["moved"][0]["to"] == now_.isoformat()


def test_an_entry_says_what_kind_of_lookup_it_is():
    good = {**holidays._table()[ROCHFORD]}
    assert holidays.unsound(good) == "" and holidays.unsound({**good, "lookup": "weekday"}) == ""
    assert "lookup is true" in holidays.unsound({**good, "lookup": "fridays"})
    assert "lookup is true" in holidays.unsound({**good, "lookup": ["bins"]})
    assert "outside Christmas" in holidays.unsound({**good, "categories": {"food": {"often": {"2026-10-01": None}}}})
    assert GSS not in holidays._table()


def test_swanseas_mondays():
    """Its search gives the usual days, and its page (read 23 Dec 2026) puts Mon 28 Dec on Tue 29 Dec."""
    assert holidays.pages("W06000011")[0].official
    assert _days("W06000011", "1228 0111 0125", bin="Pink Week") == "1229 0111 0125"
    assert _days("W06000011", "0104 0118 0201", bin="Green Week") == "0104 0118 0201"
