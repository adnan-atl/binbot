"""Bin days from the resident, in the chat, when their council isn't answering (services/own_days.py)."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.adapters.base import AdapterError, RawCollection
from app.models import (
    ChangeLog,
    CollectionEvent,
    Outbox,
    Property,
    Reminder,
    Snapshot,
    UserBinSetting,
    UserStatus,
    now,
)
from app.services import own_days, schedule, typed
from app.services.reminders import welcome_parts
from tests.test_wa_signup import PHONE, last_sent, me, say

TODAY = date.today()


def nxt(day, weeks=0):
    """The next Tuesday (say) after today, and so many weeks on."""
    first = TODAY + timedelta(days=1)
    return first + timedelta(days=(list(own_days.DAYS).index(day) - first.weekday()) % 7, weeks=weeks)


@pytest.fixture
def down(monkeypatch):
    state = {"error": AdapterError("council website is down (timed out)")}

    def fetch(council, prop):
        raise state["error"]

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    return state


@pytest.fixture(autouse=True)
def ordinary_weeks(monkeypatch):
    """No council's Christmas page: these are about the taps, whatever day the tests run."""
    monkeypatch.setattr(own_days.holidays, "council_moves", lambda *a, **k: {})
    monkeypatch.setattr(schedule, "council_moves", lambda *a, **k: {})


def joined(client, db):
    say(client, "hello")
    say(client, "e8 1aa")
    say(client, "su:addr:1")
    return me(db)


def finish(client):
    say(client, "su:time:18:00")
    return say(client, "su:go:yes")


# ---- joining in WhatsApp -------------------------------------------------------------------------

def test_somebody_whose_council_is_down_tells_us_their_days_and_is_on(client, db, down):
    u = joined(client, db)
    assert "couldn't get your bin days from Hackney Council just now" in last_sent(db)
    assert "[Tell you my days] [Wait for them] [Different address]" in last_sent(db)
    assert u.wa_step == "own"

    assert say(client, "give:kinds").startswith("Which bin?")
    assert "which day" in say(client, "give:bin:general")
    assert "How often" in say(client, "give:day:general:TUE")
    assert "Which of these Tuesdays" in say(client, "give:often:general:TUE:fortnightly")
    second = nxt("TUE", 1)
    got = say(client, f"give:week:general:TUE:fortnightly:{second:%Y%m%d}")
    assert got.startswith("Got it. General waste: every 2 weeks on Tuesday.")
    assert f"Next: {second.strftime('%a %-d %b')}." in got
    say(client, "give:often:food:FRI:weekly")
    assert say(client, "give:done").startswith("When should I nudge you?")

    welcome = finish(client)
    assert "I've saved the bin days you gave me." in welcome and "had a word" not in welcome
    u = me(db)
    assert u.status == UserStatus.active
    booked = {r.collection_date: {b["label"] for b in r.bins} for r in db.scalars(select(Reminder))}
    general = {d for d, bins in booked.items() if "General waste" in bins}
    assert general and all((d - second).days % 14 == 0 for d in general)
    assert all(d.weekday() == 4 for d, bins in booked.items() if "Food waste" in bins)


def test_somebody_who_would_rather_wait_still_finishes_joining(client, db, down):
    joined(client, db)
    assert say(client, "give:wait").startswith("When should I nudge you?")
    welcome = finish(client)
    assert "I'll keep trying" in welcome and "had a word" not in welcome
    assert me(db).status == UserStatus.active and not me(db).bin_settings


def test_a_different_address_starts_clean(client, db, down):
    joined(client, db)
    say(client, "give:often:food:FRI:weekly")
    assert say(client, "e8 1aa").startswith("Which one is your home?")
    say(client, "su:addr:1")
    assert db.scalars(select(UserBinSetting)).all() == []


def test_a_council_that_never_lets_us_look_isnt_waited_for(client, db, down, monkeypatch):
    monkeypatch.setattr(own_days, "BLOCKED", {"E09000012"})
    joined(client, db)
    assert "can't look up bin days at Hackney Council" in last_sent(db) and "Wait for" not in last_sent(db)


def test_a_council_with_only_days_gone_by_is_no_different(client, db, monkeypatch):
    old = [RawCollection("Recycling", TODAY - timedelta(days=n)) for n in (3, 17)]
    monkeypatch.setattr(schedule, "fetch_collections", lambda council, prop: old)
    u = joined(client, db)
    assert "[Tell you my days]" in last_sent(db) and u.wa_step == "own"
    assert say(client, "give:often:recycling:FRI:weekly").startswith("Got it. Recycling: every week on Friday.")
    assert [b.label for b in me(db).bin_settings] == ["Recycling"]


@pytest.mark.parametrize("words", ["give:kinds", "add a bin"])
def test_somebody_we_left_at_the_postcode_can_tell_us_later(client, db, down, words):
    u = joined(client, db)
    u.wa_step = "postcode"  # where everybody was left before 23 Dec 2026
    db.commit()
    assert say(client, words).startswith("Which bin?")
    say(client, "give:often:food:FRI:weekly")
    say(client, "give:done")
    finish(client)
    assert me(db).status == UserStatus.active and len(me(db).bin_settings) == 1


def test_an_old_button_after_starting_again_asks_for_the_postcode(client, db, down):
    joined(client, db)
    say(client, "su:restart")
    assert "postcode" in say(client, "give:kinds") and me(db).wa_step == "postcode"


def from_the_website(client, db):
    """Finished there, time and terms included, then left at the postcode question here."""
    u = joined(client, db)
    u.wa_step, u.consent_at, u.reminder_time = "postcode", now(), "21:00"
    db.commit()
    say(client, "e8 1aa")
    say(client, "su:addr:1")


@pytest.mark.parametrize("taps", [["give:wait"], ["give:often:food:FRI:weekly", "give:done"]])
def test_time_and_terms_arent_asked_twice(client, db, down, taps):
    from_the_website(client, db)
    for t in taps:
        said = say(client, t)
    assert "When should I nudge you" not in said
    u = me(db)
    assert u.status == UserStatus.active and u.reminder_time == "21:00" and u.wa_step is None


def test_somebody_already_left_at_the_time_question_only_picks_a_time(client, db, down):
    from_the_website(client, db)
    u = me(db)
    u.wa_step = "time"
    db.commit()
    say(client, "su:time:20:00")
    assert me(db).status == UserStatus.active and me(db).reminder_time == "20:00"


# ---- after joining -------------------------------------------------------------------------------

def waiting(client, db):
    joined(client, db)
    say(client, "give:wait")
    finish(client)
    return me(db)


def test_the_welcome_offers_it_to_somebody_waiting(client, db, down):
    waiting(client, db)
    bodies = [o.body for o in db.scalars(select(Outbox).where(Outbox.to_phone == PHONE))]
    assert any("I'll keep trying" in b and "[Tell you my days]" in b for b in bodies)
    assert "[Tell you my days]" in (say(client, "give:start") and last_sent(db))


def test_in_their_own_words(client, db, down):
    waiting(client, db)
    assert say(client, "Rubbish is Tuesdays").startswith("General waste on Tuesdays. How often?")
    assert say(client, "rubbish every other tuesday").startswith("Which of these Tuesdays")
    assert say(client, "recycling every week on Friday").startswith("Got it. Recycling: every week on Friday.")


@pytest.mark.parametrize("words", ["E8 1AA", "e81aa", "E8  1AA.", "My postcode is E8 1AA"])
def test_their_own_postcode_starts_the_taps(client, db, down, words):
    """We asked for it, and by the time it came they were already on (23 Dec 2026)."""
    waiting(client, db)
    assert "couldn't get your bin days from Hackney Council just now" in say(client, words)
    assert "[Tell you my days] [Wait for them]" in last_sent(db)
    assert say(client, "give:kinds").startswith("Which bin?")
    say(client, "give:often:food:FRI:weekly")
    assert [b.label for b in me(db).bin_settings] == ["Food waste"]


@pytest.mark.parametrize("words", ["N1 9GU", "E8 1AA and N1 9GU", "I sold E8 1AA so take my number off your list please"])
def test_a_postcode_that_isnt_only_theirs_goes_to_a_person(client, db, down, words):
    waiting(client, db)
    before = last_sent(db)
    assert not say(client, words) and last_sent(db) == before
    note = db.scalar(select(ChangeLog).where(ChangeLog.kind == "unrecognised"))
    assert note.diff["text"] == words


def test_a_postcode_from_somebody_paused_or_with_bins_starts_nothing(client, db, down):
    u = waiting(client, db)
    say(client, "STOP")
    assert "bin days" not in (say(client, "E8 1AA") or "")
    say(client, "START")
    say(client, "give:often:food:FRI:weekly")
    assert not say(client, "E8 1AA")
    assert u.id == me(db).id


def test_a_colour_isnt_taken_for_a_kind_of_bin(client, db, down):
    waiting(client, db)
    assert say(client, "brown bin on Thursday") == "Which bin goes out on Thursday?"


def test_telling_us_again_puts_it_right(client, db, down):
    waiting(client, db)
    say(client, "give:often:food:FRI:weekly")
    say(client, "give:often:food:MON:weekly")
    bins = me(db).bin_settings
    assert [(b.label, b.override_rule["days"]) for b in bins] == [("Food waste", ["MON"])]


def test_anybody_can_add_a_bin(client, db):
    joined(client, db)
    say(client, "su:bins:ok")
    finish(client)
    before = {b.id for b in me(db).bin_settings}
    assert say(client, "Can I add another bin please?").startswith("Which bin?")
    assert say(client, "settings") and "Add a bin" in last_sent(db)
    assert say(client, "give:often:recycling:WED:weekly").startswith("Got it. Extra recycling: every week on Wednesday.")
    new = [b for b in me(db).bin_settings if b.id not in before]
    assert len(new) == 1 and own_days.STAND_IN not in new[0].override_rule  # theirs, not a stand-in
    assert "had a word with my friends" in " ".join(welcome_parts(db, me(db)))


@pytest.mark.parametrize("tap", ["give:week:general:TUE:fortnightly:20261301", "give:bin:sofa",
                                 "give:day:general:XXX", "give:week:general:TUE:fortnightly:20270106", "give:done"])
def test_a_tap_that_makes_no_sense_saves_nothing(client, db, down, tap):
    waiting(client, db)
    assert say(client, tap)
    assert not me(db).bin_settings


# ---- the streets around them ---------------------------------------------------------------------

def street(db, user, postcode, metres, bins, source="council"):
    """A postcode so far north of theirs, with the council's dates for it."""
    home = user.property
    key = f"pc:{home.council.gss_code}:{postcode}"
    db.add(Property(postcode=postcode, council_id=home.council_id, round_key=key, uprn=f"9{metres}",
                    lat=home.lat + metres / 111_195, lng=home.lng))
    snap = Snapshot(round_key=key, council_id=home.council_id, source=source, content_hash="", raw={})
    db.add(snap)
    db.flush()
    for label, dates in bins.items():
        bt = schedule.get_or_create_bin_type(db, home.council, label)
        for d in dates:
            db.add(CollectionEvent(round_key=key, bin_type_id=bt.id, date=d, snapshot_id=snap.id))
    db.commit()


@pytest.fixture
def lonely(client, db, down):
    u = waiting(client, db)
    u.property.lat, u.property.lng = 51.54, -0.06
    db.commit()
    return u


REFUSE = [nxt("THU", w) for w in (0, 2, 4)]
FOOD = [nxt("THU", w) for w in range(5)]


def test_streets_that_agree_are_a_question_and_yes_books_their_days(client, db, lonely):
    for pc, away in (("E8 9AA", 80), ("E8 9AB", 150)):
        street(db, lonely, pc, away, {"Refuse": REFUSE, "Food waste": FOOD, "Garden waste": FOOD})
    asked = say(client, "give:start")
    assert "streets around you" in asked and asked.endswith("Same for you?")
    assert "*General waste*: every 2 weeks on Thursday" in asked and "Garden" not in asked
    assert not me(db).bin_settings  # nothing until they say so
    assert say(client, "give:near").startswith("Got it.")
    booked = {r.collection_date for r in db.scalars(select(Reminder)) for b in r.bins if b["label"] == "General waste"}
    assert set(REFUSE[1:]) <= booked


@pytest.mark.parametrize("second", [
    ("E8 9AB", 600, {"Refuse": REFUSE}, "council"),  # too far
    ("E8 9AB", 150, {"Refuse": [d + timedelta(weeks=1) for d in REFUSE]}, "council"),  # the other week
    ("E8 9AB", 150, {"Refuse": REFUSE}, "projected"),  # our own sums
    ("E8 9AB", 150, {"Refuse": REFUSE}, "manual"),  # somebody's word, not the council's
])
def test_nothing_is_offered_on_one_street_or_on_streets_that_differ(client, db, lonely, second):
    street(db, lonely, "E8 9AA", 80, {"Refuse": REFUSE})
    pc, away, bins, source = second
    street(db, lonely, pc, away, bins, source)
    assert own_days.nearby(db, me(db).property) == []
    assert "Same for you?" not in say(client, "give:start")


def test_a_christmas_move_comes_across_with_the_day():
    usual = [date(2026, 12, 4) + timedelta(weeks=w) for w in range(8)]
    council = set(usual) - {date(2026, 12, 25)} | {date(2026, 12, 28)}
    rule = own_days._as_rule(council, date(2026, 12, 23))
    assert rule["days"] == ["FRI"] and rule["moves"] == {"2026-12-25": "2026-12-28"}


@pytest.mark.parametrize("dates", [
    [date(2027, 1, 5)], [date(2027, 1, 5), date(2027, 1, 19)],  # too few to say how often
    [date(2027, 1, 5), date(2027, 1, 19), date(2027, 1, 26), date(2027, 2, 9)],  # no pattern
    [date(2027, 1, 5), date(2027, 1, 8), date(2027, 1, 12), date(2027, 1, 15)],  # twice a week
])
def test_dates_we_cant_say_exactly_arent_offered(dates):
    assert own_days._as_rule(set(dates), date(2026, 12, 23)) is None


# ---- the council is back -------------------------------------------------------------------------

def council_answers(db, user, bins):
    key = user.property.round_key
    snap = Snapshot(round_key=key, council_id=user.property.council_id, source="council", content_hash="", raw={})
    db.add(snap)
    db.flush()
    for label, dates in bins.items():
        bt = schedule.get_or_create_bin_type(db, user.property.council, label)
        for d in dates:
            db.add(CollectionEvent(round_key=key, bin_type_id=bt.id, date=d, snapshot_id=snap.id))
    db.commit()


def test_its_calendar_takes_over_when_it_agrees(client, db, down, monkeypatch):
    waiting(client, db)
    monkeypatch.setattr(typed, "find_calendar", lambda db, u: None)
    say(client, f"give:week:general:THU:fortnightly:{REFUSE[0]:%Y%m%d}")
    council_answers(db, me(db), {"Refuse": REFUSE, "Food waste": FOOD, "Garden waste": FOOD})
    typed.check(db)
    bins = {b.label: b for b in me(db).bin_settings}
    assert set(bins) == {"Refuse", "Food waste", "Garden waste"} and all(b.bin_type_id for b in bins.values())
    assert bins["Refuse"].enabled and bins["Food waste"].enabled and not bins["Garden waste"].enabled


def test_their_days_stand_and_it_goes_on_the_board_when_it_doesnt(client, db, down, monkeypatch):
    waiting(client, db)
    monkeypatch.setattr(typed, "find_calendar", lambda db, u: None)
    say(client, "give:often:general:MON:weekly")
    council_answers(db, me(db), {"Refuse": REFUSE})
    assert typed.check(db)[typed.DIFFERS] == 1
    assert [b.override_rule["days"] for b in me(db).bin_settings] == [["MON"]]


def test_saying_the_maps_days_are_wrong_brings_back_the_full_welcome(client, db, down, monkeypatch):
    """They typed their own in the end, so the welcome says whose days they are."""
    from app.services import council_maps
    from app.services.council_maps import MapBin

    rule = {"days": ["TUE"], "anchor": nxt("TUE").isoformat(), "moves": {}, "frequency": "weekly"}
    monkeypatch.setitem(council_maps.MAPS, "E09000012", lambda prop, today, http: [MapBin("general", rule)])
    assert joined(client, db).wa_step == "bins"
    say(client, "su:bins:off")
    say(client, "give:often:general:WED:weekly")
    say(client, "give:done")
    assert "I've saved the bin days you gave me." in finish(client)
