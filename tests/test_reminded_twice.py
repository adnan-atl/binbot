"""Nobody is reminded twice for one collection. Christmas 2026: Hounslow's bins went a day early
but two recycling boxes a resident had added by hand stayed on the Wednesday, and in Brighton a
bin was booked for both its new day and its usual one, because the 4:15 health check changes
dates without rebuilding reminders."""
from datetime import date, timedelta

from sqlalchemy import select

from app.adapters.base import AdapterError, RawCollection
from app.models import CollectionEvent, Reminder, User
from app.services import schedule
from app.services.normalize import describe_rule, is_daily
from app.services.reminders import top_up_reminders
from app.workers import monitor

TODAY = date.today()
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
FIRST = TODAY + timedelta(days=4)  # the bin's usual day, four days from now
WEEK = timedelta(days=7)
EARLY = timedelta(days=-1)


def _d(*days):
    return [date(2027 if m < 6 else 2026, m, d) for m, d in days]


def _join(client, db, monkeypatch, items):
    state = {"items": items, "error": None}

    def fetch(council, prop):
        if state["error"]:
            raise state["error"]
        return state["items"]

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    uid = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": "10000002"}).json()["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    return db.get(User, uid), state


def _booked(db, user):
    db.expire_all()
    return {r.collection_date: sorted(b["label"] for b in r.bins) for r in db.scalars(
        select(Reminder).where(Reminder.user_id == user.id).order_by(Reminder.collection_date))}


def test_a_box_added_by_hand_moves_with_the_councils_bins(client, db, monkeypatch):
    dates = [FIRST, FIRST + WEEK + EARLY, FIRST + 2 * WEEK, FIRST + 3 * WEEK]  # the second goes a day early
    user, _ = _join(client, db, monkeypatch, [RawCollection("Recycling", d) for d in dates])
    mine = client.get(f"/api/users/{user.id}/bins").json()
    client.put(f"/api/users/{user.id}/bins", json={"removed": [], "bins": [
        {"setting_id": b["setting_id"], "label": b["label"], "category": b["category"]} for b in mine
    ] + [{"label": "Blue box", "category": "recycling", "days": [DAYS[FIRST.weekday()]], "frequency": "weekly"}]})
    booked = _booked(db, user)
    assert booked[FIRST + WEEK + EARLY] == ["Blue box", "Recycling"]
    assert FIRST + WEEK not in booked  # the second reminder Hounslow got
    assert booked[FIRST] == booked[FIRST + 2 * WEEK] == ["Blue box", "Recycling"]
    shown = next(b for b in client.get(f"/api/users/{user.id}/bins").json() if b["label"] == "Blue box")
    assert (FIRST + WEEK + EARLY).isoformat() in shown["upcoming"] and (FIRST + WEEK).isoformat() not in shown["upcoming"]


def test_top_up_puts_right_what_the_health_check_changed(client, db, monkeypatch):
    refuse = [RawCollection("Refuse", FIRST + i * WEEK) for i in range(3)]
    user, state = _join(client, db, monkeypatch, refuse + [RawCollection("Food", FIRST)])
    assert set(_booked(db, user)) == {FIRST, FIRST + WEEK, FIRST + 2 * WEEK}
    # The second refuse collection moves a day earlier, and food is now listed with the third
    state["items"] = [refuse[0], RawCollection("Refuse", FIRST + WEEK + EARLY), refuse[2],
                      RawCollection("Food", FIRST), RawCollection("Food", FIRST + 2 * WEEK)]
    monitor.health_check(db)
    top_up_reminders(db)
    assert _booked(db, user) == {FIRST: ["Food", "Refuse"], FIRST + WEEK + EARLY: ["Refuse"],
                                 FIRST + 2 * WEEK: ["Food", "Refuse"]}
    before = _booked(db, user)
    assert top_up_reminders(db) == 0 and _booked(db, user) == before


def test_a_council_that_only_gives_the_next_date(client, db, monkeypatch):
    """Brighton: one date per bin. Booked a week or two ahead from the pattern, and then the next
    one turns out to be a day early. Only that one moves: the week after isn't known yet."""
    user, state = _join(client, db, monkeypatch, [RawCollection("Refuse", FIRST + i * WEEK) for i in range(2)])
    state["items"] = [RawCollection("Refuse", FIRST + EARLY)]
    monitor.health_check(db)
    top_up_reminders(db)
    assert _booked(db, user) == {FIRST + EARLY: ["Refuse"], FIRST + WEEK: ["Refuse"]}


def test_a_page_that_lists_less_than_it_did_cancels_nothing(client, db, monkeypatch):
    user, state = _join(client, db, monkeypatch, [RawCollection("Refuse", FIRST), RawCollection("Food", FIRST),
                                                  RawCollection("Refuse", FIRST + WEEK)])
    state["items"] = [RawCollection("Food", FIRST)]  # Glasgow, 20 Dec 2026
    monitor.health_check(db)
    top_up_reminders(db)
    assert _booked(db, user) == {FIRST: ["Food", "Refuse"], FIRST + WEEK: ["Refuse"]}


def test_a_reminder_about_to_go_is_left_alone(client, db, monkeypatch):
    from app.services import reminders

    user, state = _join(client, db, monkeypatch, [RawCollection("Refuse", FIRST), RawCollection("Refuse", FIRST + WEEK)])
    monkeypatch.setattr(reminders, "SETTLED", timedelta(days=5))
    state["items"] = [RawCollection("Refuse", FIRST), RawCollection("Refuse", FIRST + WEEK),
                      RawCollection("Food", FIRST), RawCollection("Food", FIRST + WEEK)]
    schedule.refresh_round(db, user.property)
    from app.services.signup import add_new_bins

    add_new_bins(db, user.property.round_key)
    for r in db.scalars(select(Reminder).where(Reminder.user_id == user.id)):
        r.bins = [b for b in r.bins if b["label"] == "Refuse"]
    db.commit()
    top_up_reminders(db)
    assert _booked(db, user) == {FIRST: ["Refuse"], FIRST + WEEK: ["Food", "Refuse"]}


def test_the_pattern_carries_on_from_the_usual_day(client, db, monkeypatch):
    """The last date the council gave had moved, then its site went quiet. Counting on from it put
    every later date a day out (Brighton, 18 Dec 2026)."""
    user, state = _join(client, db, monkeypatch, [RawCollection("Refuse", FIRST + EARLY)])
    prop = user.property
    bt = db.scalar(select(CollectionEvent.bin_type_id).where(CollectionEvent.round_key == prop.round_key))
    for back in (1, 2, 3):
        db.add(CollectionEvent(round_key=prop.round_key, bin_type_id=bt, date=FIRST - back * WEEK))
    db.commit()
    state["error"] = AdapterError("site down", retryable=True)
    schedule.refresh_round(db, prop)
    future = sorted(e.date for e in db.scalars(select(CollectionEvent).where(
        CollectionEvent.round_key == prop.round_key, CollectionEvent.date >= TODAY)))
    assert future[:3] == [FIRST + EARLY, FIRST + WEEK, FIRST + 2 * WEEK]


def test_moved_dates():
    moved = schedule.moved_dates
    wed23, tue22 = _d((12, 23), (12, 22))
    assert moved(_d((12, 9), (12, 16), (12, 22), (12, 30), (1, 6))) == {wed23: tue22}  # Hounslow
    assert moved(_d((12, 22), (12, 30), (1, 6), (1, 13))) == {wed23: tue22}  # the same, just joined
    # Windsor slips further than half way to the next one, week after week
    windsor = moved(_d((12, 10), (12, 17), (12, 24), (1, 5), (1, 11), (1, 16), (1, 22)))
    assert windsor == dict(zip(_d((12, 31), (1, 7), (1, 14), (1, 21)), _d((1, 5), (1, 11), (1, 16), (1, 22))))
    # Twice a week (Hammersmith & Fulham): the Friday moves, the Tuesday doesn't
    assert moved(_d((12, 15), (12, 18), (12, 22), (12, 27), (12, 29), (1, 2), (1, 5), (1, 8), (1, 15))) == \
        dict(zip(_d((12, 25), (1, 1)), _d((12, 27), (1, 2))))
    # Two Tuesdays running in place of Fridays don't make Tuesday a bin day (Buckinghamshire)
    bucks = moved(_d((12, 4), (12, 11), (12, 18), (12, 29), (1, 5), (1, 11), (1, 16), (1, 22), (1, 29)))
    assert bucks == dict(zip(_d((12, 25), (1, 1), (1, 8), (1, 15)), _d((12, 29), (1, 5), (1, 11), (1, 16))))
    # Nothing moved, too little to go on, or the round changed day for good
    for dates in (_d((12, 16), (12, 23), (12, 30)), _d((12, 23)), _d((12, 23), (12, 31)),
                  _d((11, 2), (11, 9), (11, 16), (11, 25), (12, 2), (12, 9))):
        assert moved(dates) == {}


def test_christmas_moving_a_weekly_bin_about_doesnt_make_it_daily():
    rule = describe_rule(_d((12, 24), (1, 5), (1, 11), (1, 16), (1, 22)))  # Windsor, a new sign-up
    assert rule["days"] == ["FRI"] and rule["frequency"] == "weekly"
    assert is_daily(describe_rule([TODAY + timedelta(days=i) for i in range(14)])["days"])
