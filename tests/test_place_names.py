"""The welcome names the place people say they live in, not the town their post goes through."""
from types import SimpleNamespace as N

import pytest

from app.services import geo, schedule
from app.services.reminders import home_line

PC = "BR5 1AA"


def answer(monkeypatch, provider, payload):
    s = N(os_places_api_key="k", ideal_postcodes_api_key="k")
    monkeypatch.setattr(geo.httpx, "get", lambda *a, **k: N(status_code=200, json=lambda: payload))
    return geo._PROVIDERS[provider](s, PC)


def ideal(monkeypatch, place, **more):
    return answer(monkeypatch, "ideal_postcodes", {"result": [
        {"uprn": 1, "line_1": "5 Elm Road", "line_2": place, "line_3": "", "post_town": "ORPINGTON",
         "postcode": PC, "building_number": "5", "dependant_locality": place, **more}]})[0]


def os(monkeypatch, place):
    return answer(monkeypatch, "os_places", {"results": [{"DPA": {
        "UPRN": "1", "ADDRESS": f"5, ELM ROAD, {place}, ORPINGTON, {PC}", "BUILDING_NUMBER": "5",
        "DEPENDENT_LOCALITY": place, "POST_TOWN": "ORPINGTON"}}]})[0]


def said(hit):
    return home_line(N(property=N(address_line=hit.line, postcode=PC, locality=hit.locality)))


def test_both_address_searches_give_the_place(monkeypatch):
    assert said(ideal(monkeypatch, "Petts Wood")) == "5 Elm Road, Petts Wood"
    assert said(os(monkeypatch, "PETTS WOOD")) == "5 Elm Road, Petts Wood"


def test_no_place_of_its_own_keeps_the_town(monkeypatch):
    assert said(ideal(monkeypatch, "")) == "5 Elm Road, Orpington"


@pytest.mark.parametrize("place", ["Lufton Trading Estate", "Gloucester Business Park", "Manchester Airport",
                                   "Aintree Racecourse Retail & Bus Pk"])
def test_nobody_lives_in_a_business_park(monkeypatch, place):
    assert said(ideal(monkeypatch, place)) == "5 Elm Road, Orpington"


def test_a_house_name_or_a_road_is_never_taken_for_the_place():
    def home(line):
        return home_line(N(property=N(address_line=line, postcode=PC, locality=None)))
    assert home(f"ROSE COTTAGE, HIGH STREET, ORPINGTON, {PC}") == "Rose Cottage, Orpington"
    assert home(f"4 Trinity Court, The Broadway, Orpington, {PC}") == "4 Trinity Court, Orpington"


@pytest.mark.parametrize("given, want", [
    ("LANE END", "Lane End"), ("PARK STREET", "Park Street"), ("NORTON SUB HAMDON", "Norton sub Hamdon"),
    ("STOW ON THE WOLD", "Stow on the Wold"), ("THORPE-LE-SOKEN", "Thorpe-le-Soken"), ("PEN-Y-FAI", "Pen-y-Fai"),
    ("CHANDLER'S FORD", "Chandler's Ford"), ("STOKE D'ABERNON", "Stoke D'Abernon"), ("THE PARK", "The Park")])
def test_places_are_written_the_way_people_write_them(monkeypatch, given, want):
    assert said(os(monkeypatch, given)) == f"5 Elm Road, {want}"


def test_joining_remembers_the_place(client, db, monkeypatch):
    monkeypatch.setattr(geo, "_looked_up", lambda pc: [
        geo.AddressHit("77", "5, Elm Road, Petts Wood, Orpington", "5", locality="Petts Wood")])
    prop = schedule.resolve_property(db, "E8 1AA", "77", "5", "5, Elm Road, Petts Wood, Orpington")
    db.commit()
    db.expire_all()
    assert home_line(N(property=prop)) == "5 Elm Road, Petts Wood"
