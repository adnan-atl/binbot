"""Streets' days are saved while the council answers, and offered when it doesn't (services/saved_days.py)."""
import io
import time
import zipfile
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.adapters.base import AdapterError, NoCollectionsForAddress, RawCollection
from app.adapters.manual import expand_rule
from app.models import CollectionEvent, Property, Reminder, SavedRound, User
from app.services import geo, lookup_check, ons_addresses, own_days, saved_days, schedule
from tests.test_own_days import down, finish, joined, nxt, ordinary_weeks  # noqa: F401
from tests.test_wa_signup import last_sent, me, say

FEB = date(2027, 2, 1)  # a Monday, with no holiday near it
NIGHT = datetime(2027, 2, 1, 0, 15, tzinfo=UTC)
HACKNEY = "E09000012"


def days(*ns, start=FEB):
    return [start + timedelta(days=n) for n in ns]


# ---- what the answers add up to ------------------------------------------------------------------

def one_at_a_time(weeks, first, asked):
    """A council that only ever says the next date."""
    r = {"days": [saved_days.WEEKDAYS[first.weekday()]], "frequency": weeks, "anchor": first.isoformat()}
    return [(a, expand_rule(r, a, 40)[:1]) for a in asked]


@pytest.mark.parametrize("often", ["weekly", "fortnightly", "three_weekly"])
@pytest.mark.parametrize("phase", range(0, 21, 3))
def test_one_date_at_a_time_is_never_worked_out_wrong(often, phase):
    first = FEB + timedelta(days=phase)
    asked = days(0, 10, 20, 30, 40)
    for n in range(1, 6):
        got = saved_days.rule(one_at_a_time(often, first, asked[:n]))
        assert got is None or got["frequency"] == often
    assert got and expand_rule(got, FEB, 60) == expand_rule({**got, "anchor": first.isoformat()}, FEB, 60)


def test_asked_every_other_week_a_weekly_bin_isnt_called_fortnightly():
    assert saved_days.rule(one_at_a_time("weekly", FEB + timedelta(days=2), days(0, 14, 28))) is None


def test_several_dates_are_enough_at_once():
    assert saved_days.rule([(FEB, days(3, 17, 31))])["frequency"] == "fortnightly"
    assert saved_days.rule([(FEB, days(3))]) is None
    assert saved_days.rule([(FEB, days(3, 18, 31))]) is None  # no pattern of ours


def test_christmas_says_nothing_about_the_usual_day():
    asked = date(2026, 12, 28)
    moved = [date(2027, 1, 2), date(2027, 1, 14), date(2027, 1, 28), date(2027, 2, 11)]
    got = saved_days.rule([(asked, moved)])
    assert (got["days"], got["frequency"]) == (["THU"], "fortnightly")
    assert saved_days.rule([(asked, moved[:2])]) is None


def test_a_bin_that_went_out_the_day_we_asked_may_be_missing():
    assert saved_days.rule([(FEB, days(14, 28)), (FEB + timedelta(days=10), days(14, 28, 42))])["frequency"] == "fortnightly"


def test_a_round_that_changed_goes_by_the_later_answers():
    got = saved_days.rule([(FEB, days(1, 15, 29)), (FEB + timedelta(days=56), days(59, 73, 87))])
    assert got["days"] == ["THU"]


def row(bins, asked=FEB, **kw):
    return SavedRound(**{"gss_code": HACKNEY, "postcode": "E8 1AA", "homes": ["1"], "misses": 0, "ready": True,
                         "visits": [{"asked": asked.isoformat(), "bins": {k: [d.isoformat() for d in v] for k, v in bins.items()}}],
                         **kw})


def test_a_street_is_all_its_bins_or_none():
    refuse, recycling = days(3, 17, 31), days(10, 24, 38)
    assert set(saved_days.rules(row({"Refuse": refuse, "Recycling": recycling}))) == {"general", "recycling"}
    assert saved_days.rules(row({"Refuse": refuse, "Recycling": days(10)})) == {}
    assert saved_days.rules(row({"Recycling": recycling})) == {}
    # Two recycling containers: fine together, nothing when they go out in different weeks
    assert set(saved_days.rules(row({"Refuse": refuse, "Recycling box": recycling, "Recycling bag": recycling}))) == {"general", "recycling"}
    assert saved_days.rules(row({"Refuse": refuse, "Recycling box": recycling, "Recycling bag": refuse})) == {}
    # Garden waste is a paid extra: never passed on, and doesn't hold the rest up
    assert set(saved_days.rules(row({"Refuse": refuse, "Garden waste": days(4)}))) == {"general"}


# ---- somebody joins while the council is down ----------------------------------------------------

@pytest.fixture
def kept(db, down, monkeypatch):  # noqa: F811
    monkeypatch.setattr(saved_days, "BREAKS", [])  # whatever day the tests run
    today = own_days._today()
    r = row({"Refuse": [nxt("TUE", w) for w in (0, 2, 4)], "Food waste": [nxt("TUE", w) for w in range(5)]}, asked=today)
    db.add(r)
    db.commit()
    return r


def test_joining_in_whatsapp_shows_the_streets_days_to_say_yes_to(client, db, kept):
    assert joined(client, db).wa_step == "bins"
    asked = last_sent(db)
    assert "told me about your street earlier" in asked and "Looks right?" in asked and "share big bins" in asked
    assert db.scalars(select(Reminder)).first() is None
    say(client, "su:bins:ok")
    welcome = finish(client)
    assert welcome.startswith("Next up: ") and "checked in with" not in asked
    u = me(db)
    assert u.lookup_source == "saved" and all(b.override_rule[own_days.STAND_IN] for b in u.bin_settings)
    assert db.scalars(select(Reminder)).first() is not None
    assert db.scalars(select(CollectionEvent)).first() is None  # never the street's calendar


def test_saying_its_off_goes_straight_to_telling_us(client, db, kept):
    joined(client, db)
    assert say(client, "su:bins:off").startswith("Which bin?")
    assert me(db).bin_settings == []


def test_joining_on_the_website_shows_them_too(client, db, kept):
    j = client.post("/api/signup/start", json={"postcode": "E8 1AA", "uprn": "10000002"}).json()
    assert (j["source"], j["error"], j["council_down"]) == ("saved", None, False)
    assert {b["label"]: b["frequency"] for b in j["bins"]} == {"General waste": "fortnightly", "Food waste": "weekly"}


def test_flats_and_old_answers_get_nothing(client, db, kept):
    joined(client, db)
    home = db.scalar(select(Property))
    today = own_days._today()
    assert own_days.saved_for(db, home)
    assert own_days.saved_for(db, home, today + timedelta(weeks=20)) == []
    home.address_line = "Flat 2, 1 Example Road"
    assert own_days.saved_for(db, home) == []


def test_nothing_is_said_about_a_holiday_week_we_cant_place(client, db, kept, monkeypatch):
    joined(client, db)
    home, today = db.scalar(select(Property)), own_days._today()
    monkeypatch.setattr(saved_days, "BREAKS", [(today, today + timedelta(days=8))])
    assert own_days.saved_for(db, home) == []


# ---- asking the councils -------------------------------------------------------------------------

@pytest.fixture
def council(monkeypatch):
    """Hackney is an area we save. What it says is up to the test; returns that, and which homes were asked."""
    said, asked = {}, []

    def fetch(c, home):
        asked.append(home.uprn or home.house_number)
        got = said.get(asked[-1], NoCollectionsForAddress("no collections"))
        if isinstance(got, Exception):
            raise got
        return [RawCollection(k, d) for k, ds in got.items() for d in ds]

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    monkeypatch.setattr(saved_days, "AREAS", {HACKNEY: saved_days.Area("Hackney", "LN")})
    monkeypatch.setattr(saved_days, "APART", 0)
    return said, asked


def ask(now=NIGHT):
    return saved_days._ask_council(HACKNEY, time.monotonic() + 60, now)


def waiting_rows(db, n=1, homes=("1", "2", "3", "4")):
    for i in range(n):
        db.add(SavedRound(gss_code=HACKNEY, postcode=f"E8 {i}AA", homes=list(homes), due_at=NIGHT))
    db.commit()


def kept_row(db):
    db.expire_all()
    return db.scalar(select(SavedRound))


def test_it_tries_another_home_until_one_has_bins(db, council):
    said, _ = council
    said["1"], said["2"] = {"Communal refuse": days(3)}, {"Refuse": days(3, 17, 31)}
    waiting_rows(db)
    assert ask() == {"asked": 2, "answered": 1, "failed": 0}
    r = kept_row(db)
    assert r.homes[0] == "2" and r.ready and r.visits[0]["bins"] == {"Refuse": [d.isoformat() for d in days(3, 17, 31)]}
    assert r.due_at.replace(tzinfo=UTC) == NIGHT + saved_days.KNOWN
    assert ask()["asked"] == 0  # not again tonight


def test_an_address_the_council_has_nothing_for_isnt_its_fault(db, council):
    council[0]["1"] = AdapterError("MoleValley: ValueError: No collection data found for UPRN provided.")
    council[0]["2"] = {"Refuse": days(3, 17, 31)}
    waiting_rows(db)
    assert ask() == {"asked": 2, "answered": 1, "failed": 0}


def test_one_date_is_asked_about_again_sooner(db, council):
    council[0]["1"] = {"Refuse": days(3)}
    waiting_rows(db)
    ask()
    assert not kept_row(db).ready
    assert ask(NIGHT + timedelta(days=9))["asked"] == 0
    assert ask(NIGHT + timedelta(days=10))["asked"] == 1


def test_a_council_having_a_bad_night_is_left_alone(db, council):
    for h in "1234":
        council[0][h] = AdapterError("council website is down (timed out)")
    waiting_rows(db, 9)
    assert ask() == {"asked": 3, "answered": 0, "failed": 3}
    assert not kept_row(db).visits


def test_never_more_than_a_nights_worth(db, council, monkeypatch):
    monkeypatch.setattr(saved_days, "A_NIGHT", 5)
    council[0]["1"] = {"Refuse": days(3)}
    waiting_rows(db, 9)
    assert ask()["asked"] == 5


def test_people_come_first(db, council, monkeypatch):
    waiting_rows(db)
    db.add(User(referral_code="here", last_active_at=datetime.now(UTC)))
    db.commit()
    monkeypatch.setattr(lookup_check, "LOOK_AGAIN", 0.01)
    assert saved_days._ask_council(HACKNEY, time.monotonic() + 0.1, NIGHT)["asked"] == 0
    assert council[1] == []


def test_it_never_pays_for_an_address_or_touches_a_calendar(db, council, monkeypatch):
    monkeypatch.setattr(geo, "lookup_addresses", lambda *a, **k: pytest.fail("that costs money"), raising=False)
    council[0]["1"] = {"Refuse": days(3, 17, 31)}
    waiting_rows(db)
    ask()
    assert db.scalars(select(Property)).all() == [] and db.scalars(select(CollectionEvent)).all() == []


def test_new_postcodes_are_asked_about_the_same_night(db, council, monkeypatch):
    """24 Dec 2026, the first night: they were filled in as due a moment after the night began, so none was."""
    homes = [str(100000000000 + i) for i in range(6)]
    council[0].update({h: {"Refuse": days(3, 17, 31)} for h in homes})
    monkeypatch.setattr(saved_days.fill, "__defaults__", (lambda region, councils: {(HACKNEY, "E8 1AA"): homes},))
    assert saved_days.collect(db)["Hackney"] == {"asked": 1, "answered": 1, "failed": 0}


def test_switched_off_it_does_nothing(db, monkeypatch):
    monkeypatch.setattr(saved_days.get_settings(), "save_ahead", False)
    monkeypatch.setattr(saved_days, "fill", lambda db, now: pytest.fail("off"))
    assert saved_days.collect(db) == {}


def test_it_waits_for_christmas_where_that_is_all_a_council_can_say(db, monkeypatch):
    asked = []
    monkeypatch.setattr(saved_days, "fill", lambda db, now: 0)
    monkeypatch.setattr(saved_days, "_ask_council", lambda gss, until, now: asked.append(gss))
    saved_days.collect(db, datetime(2026, 12, 28, 0, 15, tzinfo=UTC))
    assert asked == ["E06000054"]  # Wiltshire says two months
    saved_days.collect(db, datetime(2027, 1, 10, 0, 15, tzinfo=UTC))
    assert sorted(asked[1:]) == sorted(saved_days.AREAS)


def test_a_council_that_goes_by_name_lists_its_own_homes(db, council, monkeypatch):
    names = ["FLAT 1, 2 EXAMPLE ROAD, E8 0AA", "ROSE COTTAGE, EXAMPLE ROAD, E8 0AA"]
    monkeypatch.setattr(saved_days, "AREAS", {HACKNEY: saved_days.Area("Hackney", "LN", homes=lambda pc: names)})
    council[0]["ROSE COTTAGE"] = {"Refuse": days(3, 17, 31)}
    waiting_rows(db, homes=())
    assert ask() == {"asked": 2, "answered": 1, "failed": 0}
    assert council[1] == ["ROSE COTTAGE"]


def test_waverleys_list():
    def site(request):
        if request.method == "GET":
            return httpx.Response(200, text='<a href="mop.php?serviceID=A&Track=abc123&seq=2">Find</a>')
        assert "Track=abc123&seq=2" in str(request.url)
        return httpx.Response(200, text='<a class="app-subnav__link x" aria-label="1, EXAMPLE ROAD, TOWN">1</a>'
                                        '<a class="app-subnav__link x" aria-label="Back">b</a>')

    assert saved_days.waverley_homes("GU8 9ZZ", httpx.Client(transport=httpx.MockTransport(site))) == ["1, EXAMPLE ROAD, TOWN"]


# ---- the free list of addresses ------------------------------------------------------------------

def directory(rows):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Data/ONSUD_LN.csv", "\ufeffUPRN,PCDS,LAD26CD\n" + "".join(f"{','.join(r)}\n" for r in rows))
        z.writestr("Data/ONSUD_SE.csv", "UPRN,PCDS,LAD26CD\n")
    return out.getvalue()


def test_the_directory_is_read_a_piece_at_a_time():
    data = directory([(str(100000000000 + i), "E8 1AA" if i % 2 else "N1 1AA", HACKNEY if i % 2 else "E09000019") for i in range(3000)])
    links = []

    def site(request):
        if request.url.path == "/start":
            links.append(1)
            return httpx.Response(302, headers={"location": f"https://x.test/file{len(links)}"})
        if request.url.path == "/file1" and len(links) == 1 and request.headers["range"] != "bytes=0-0":
            return httpx.Response(403)  # the link ran out
        a, b = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        return httpx.Response(206, content=data[a:b + 1], headers={"content-range": f"bytes {a}-{b}/{len(data)}"})

    far = ons_addresses.FarFile("https://x.test/start", httpx.Client(transport=httpx.MockTransport(site)))
    got = ons_addresses.postcodes(io.BufferedReader(far, 2048), "LN", {HACKNEY})
    assert {k: len(v) for k, v in got.items()} == {(HACKNEY, "E8 1AA"): 1500} and len(links) == 2


def test_the_postcodes_are_filled_in_once(db, council, monkeypatch):
    monkeypatch.setattr(saved_days, "AREAS", {HACKNEY: saved_days.Area("Hackney", "LN", only=("E8",))})
    many = [str(100000000000 + i) for i in range(40)]
    calls = []

    def read(region, councils):
        calls.append(region)
        return {(HACKNEY, "E8 1AA"): many, (HACKNEY, "E8 1AB"): many[:2], (HACKNEY, "E9 1AA"): many}

    assert saved_days.fill(db, NIGHT, read) == 1 and saved_days.fill(db, NIGHT, read) == 0
    r = kept_row(db)
    assert calls == ["LN"] and r.postcode == "E8 1AA" and len(r.homes) == len(set(r.homes)) == 6
    assert "0 of 1 postcodes" in saved_days.look(db)[0]
