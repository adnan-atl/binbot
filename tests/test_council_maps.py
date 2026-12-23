"""A council's own map gives the days while its bin checker is down (services/council_maps.py)."""
import json
from datetime import date
from types import SimpleNamespace as NS

import httpx
import pytest
from sqlalchemy import select

from app.models import CollectionEvent, Outbox, Reminder, UserStatus
from app.services import council_maps, holidays, own_days
from app.services.council_maps import MapBin
from tests.test_own_days import down, finish, joined, nxt, ordinary_weeks, waiting  # noqa: F401
from tests.test_wa_signup import last_sent, me, say

UPRN = "100000000001"
TODAY = date(2026, 12, 23)


def page(day="Wednesday", zone="B"):
    said = f'<li class="x"><b>Your collection day is:</b> {day} <br>\n<b>Your collection zone is:</b> {zone}<br></li>'
    return f'var a = 1;\ndocument.getElementById("DR1").innerHTML={json.dumps(said)};\n'


def hounslow(answer, home=UPRN, **prop):
    """Hounslow's map, answering one postcode with a home on another street first."""
    def handle(request):
        if request.url.path.endswith("findLocation"):
            homes = [{"Description": f"1 OTHER ROAD, <b>W4</b> @ {n}", "Id": n[-1], "X": 1.0, "Y": 2.0} for n in ("199", home)]
            return httpx.Response(200, text=f"cb({json.dumps({'Locations': homes})});")
        assert f"id={home[-1]}" in request.url.params["query"]
        return httpx.Response(200, text=answer) if isinstance(answer, str) else httpx.Response(answer)

    p = NS(**{"postcode": "W4 9ZZ", "uprn": UPRN, "parent_uprn": None, "address_line": "1 Example Road, London",
              "council": NS(gss_code="E09000018", name="Hounslow"), **prop})
    return p, httpx.Client(transport=httpx.MockTransport(handle))


# ---- reading Hounslow's map ----------------------------------------------------------------------

@pytest.fixture
def the_real_page(monkeypatch):
    """Undo the 'no Christmas page' of the tests borrowed from test_own_days."""
    monkeypatch.undo()


def dates(bins, kind, today=TODAY, days=40):
    rule = next(b.rule for b in bins if b.category == kind)
    moves = {**holidays.council_moves("E09000018", kind), **rule["moves"]}
    return [d for d in own_days.expand_rule({**rule, "moves": moves}, today, days)]


def test_it_gives_the_dates_the_council_gave_before_its_checker_went_down(the_real_page):
    """Zone B on a Wednesday, as the checker had it on 22 Dec 2026, Christmas and all."""
    bins = council_maps.look(*hounslow(page())[:1], TODAY, hounslow(page())[1])
    assert [b.category for b in bins] == ["general", "recycling", "food"]
    start = date(2026, 11, 10)
    assert dates(bins, "general", start, 72) == [
        date(2026, 11, 11), date(2026, 11, 25), date(2026, 12, 9), date(2026, 12, 22), date(2027, 1, 6), date(2027, 1, 20)]
    weekly = [date(2026, 11, 11), date(2026, 11, 18), date(2026, 11, 25), date(2026, 12, 2), date(2026, 12, 9),
              date(2026, 12, 16), date(2026, 12, 22), date(2026, 12, 30), date(2027, 1, 6), date(2027, 1, 13), date(2027, 1, 20)]
    assert dates(bins, "recycling", start, 72) == dates(bins, "food", start, 72) == weekly


def test_zone_a_is_the_other_weeks_and_new_years_day_moves(the_real_page):
    p, http = hounslow(page("Friday", "A"))
    assert dates(council_maps.look(p, TODAY, http), "general")[:3] == [date(2027, 1, 2), date(2027, 1, 15), date(2027, 1, 29)]


def test_easter_is_a_day_later():
    p, http = hounslow(page("Friday", "A"))
    assert date(2027, 3, 27) in dates(council_maps.look(p, date(2027, 3, 20), http), "general", date(2027, 3, 20))


@pytest.mark.parametrize("answer", [page("", ""), page("Wednesday", ""), page("Wednesday", "C"), "var a = 1;", 503])
def test_a_map_that_doesnt_say_gives_nothing(answer):
    p, http = hounslow(answer)
    assert council_maps.look(p, TODAY, http) == []


@pytest.mark.parametrize("prop", [{"address_line": "Flat 2, 1 Example Road"}, {"parent_uprn": "5"}, {"uprn": None},
                                  {"uprn": "100000000009"}, {"council": NS(gss_code="E09000012", name="Hackney")}])
def test_flats_and_homes_it_doesnt_know_get_nothing(prop):
    p, http = hounslow(page(), **prop)
    assert council_maps.look(p, TODAY, http) == []


def test_it_stops_before_the_calendar_we_read_runs_out():
    p, http = hounslow(page())
    assert council_maps.look(p, date(2027, 4, 10), http) == []


# ---- joining -------------------------------------------------------------------------------------

@pytest.fixture
def mapped(monkeypatch, down):  # noqa: F811
    rule = {"days": ["TUE"], "anchor": nxt("TUE").isoformat(), "moves": {}}
    monkeypatch.setitem(council_maps.MAPS, "E09000012", lambda prop, today, http: [
        MapBin("general", {**rule, "frequency": "fortnightly"}), MapBin("recycling", {**rule, "frequency": "weekly"})])


def test_joining_in_whatsapp_shows_the_maps_days_to_say_yes_to(client, db, mapped):
    u = joined(client, db)
    asked = last_sent(db)
    assert u.wa_step == "bins" and "Looks right?" in asked and "council's map" in asked
    assert f"Every 2 weeks on Tuesday. Next: {nxt('TUE').strftime('%a %-d %b')}" in asked
    assert "share big bins" in asked
    say(client, "su:bins:ok")
    welcome = finish(client)
    assert "from Hackney Council's map" in welcome and "had a word" not in welcome
    u = me(db)
    assert u.status == UserStatus.active and all(b.override_rule[own_days.STAND_IN] for b in u.bin_settings)
    assert db.scalars(select(Reminder)).first() is not None
    assert db.scalars(select(CollectionEvent)).first() is None  # the street's calendar is still the council's to give


def test_saying_its_off_goes_straight_to_telling_us(client, db, mapped):
    joined(client, db)
    assert say(client, "su:bins:off").startswith("Which bin?")
    say(client, "give:often:general:FRI:weekly")
    assert [(b.label, b.override_rule["days"]) for b in me(db).bin_settings] == [("General waste", ["FRI"])]
    assert say(client, "give:done").startswith("When should I nudge you?")
    assert "the bin days you gave me" in finish(client)


def test_joining_on_the_website_shows_them_too(client, db, mapped):
    r = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": "10000002"})
    j = r.json()
    assert (j["source"], j["error"], j["council_down"]) == ("map", None, False)
    assert {b["label"]: b["frequency"] for b in j["bins"]} == {"General waste": "fortnightly", "Recycling": "weekly"}


def test_somebody_already_waiting_is_asked(client, db, down, monkeypatch):  # noqa: F811
    waiting(client, db)
    monkeypatch.setitem(council_maps.MAPS, "E09000012", lambda prop, today, http: [
        MapBin("food", {"days": ["TUE"], "frequency": "weekly", "anchor": nxt("TUE").isoformat(), "moves": {}})])
    asked = say(client, "E8 1AA")
    assert "its map has your home" in asked and "Is this right?" in asked
    assert "[Yes, that's right]" in last_sent(db)
    assert say(client, "give:near").startswith("Got it.")
    assert [b.label for b in me(db).bin_settings] == ["Food waste"]


def test_a_map_that_isnt_answering_changes_nothing(client, db, down, monkeypatch):  # noqa: F811
    def broken(prop, today, http):
        raise httpx.ConnectError("down")

    monkeypatch.setitem(council_maps.MAPS, "E09000012", broken)
    assert joined(client, db).wa_step == "own"
    assert any("Tell you my days" in o.body for o in db.scalars(select(Outbox)))
