"""Councils whose lookup we found broken on 23 Dec 2026 and mended. The addresses are made up."""
import json
from datetime import date, timedelta

import httpx
import pytest

from app.adapters import barking, flintshire, newer, recollect, thurrock, ukbcd
from app.adapters.base import AdapterError, LookupInput, MissingInput, NoCollectionsForAddress, RawCollection
from app.adapters.registry import BLOCKED, load_specs
from app.adapters.ukbcd import UKBCDAdapter

TODAY = date(2026, 12, 23)


def _site(answer):
    asked = []

    def reply(req):
        asked.append(req.url)
        said = answer(req)
        return httpx.Response(200, text=said) if isinstance(said, str) else httpx.Response(200, json=said)

    return httpx.Client(transport=httpx.MockTransport(reply)), asked


# ---- ReCollect: Nottingham, Bassetlaw

PARCELS = [{"type": "parcel", "place_id": p, "service_id": 7, "name": n} for p, n in (
    ("one", "1 Mill Lane, Retford, DN22 9ZZ"), ("ten", "10 Mill Lane, Retford, DN22 9ZZ"),
    ("flat", "Flat 1 10 Mill Lane, Retford, DN22 9ZZ"), ("cot", "Rose Cottage, Mill Lane, Retford, DN22 9ZZ"),
    ("far", "1 Mill Lane, Worksop, S80 9ZZ"))]


def _recollect(**home):
    def answer(req):
        if req.url.path.endswith("/events"):
            return {"events": [{"day": "2026-12-25", "flags": [{"name": "holiday", "subject": "Christmas Day"}]},
                               {"day": "2026-12-30", "flags": [{"name": "REFUSE", "subject": "Green Bin", "event_type": "pickup"}]}]}
        return PARCELS if "place_qualifier_id" in req.url.params else \
            [{"type": "place_qualifier", "name": "DN22 9ZZ", "qualifier_id": "q"}]

    http, asked = _site(answer)
    return recollect.fetch("BassetlawDistrictCouncil", LookupInput("DN22 9ZZ", **home), client=http, today=TODAY), asked


@pytest.mark.parametrize("home, place", [
    ({"house_number": "1", "address_line": "1 MILL LANE, RETFORD"}, "one"),
    ({"house_number": "10", "address_line": "10 MILL LANE, RETFORD"}, "ten"),
    ({"house_number": "FLAT 1", "address_line": "FLAT 1, 10 MILL LANE, RETFORD"}, "flat"),
    ({"house_number": "ROSE COTTAGE", "address_line": "ROSE COTTAGE, MILL LANE, RETFORD"}, "cot")])
def test_recollect_finds_the_one_home(home, place):
    got, asked = _recollect(**home)
    assert got == [RawCollection("Green Bin", date(2026, 12, 30))]
    assert asked[-1].path == f"/api/places/{place}/services/7/events"


def test_recollect_never_takes_the_nearest():
    with pytest.raises(AdapterError):
        _recollect(house_number="4", address_line="4 MILL LANE, RETFORD")
    with pytest.raises(MissingInput):
        _recollect(house_number="1")


# ---- Barking and Dagenham

def test_barking_reads_the_next_date_and_the_ones_after():
    homes = [{"id": "100000001", "address": "1 MILL LANE, BARKING, IG11 9ZZ"}, {"id": "100000010", "address": "10 MILL LANE, BARKING, IG11 9ZZ"}]
    bins = [{"bin_name": "Grey Bin  (Non-Recyclable)", "nextcollection": "Tuesday 29 December 2026",
             "futurecollections": ["Tuesday 05 January 2027"]}, {"bin_name": "Green Bin", "nextcollection": "", "futurecollections": []}]
    http, asked = _site(lambda r: {"results": bins if "/rest/bin/" in r.url.path else homes})
    assert barking.fetch(LookupInput("IG11 9ZZ", house_number="1"), client=http) == [
        RawCollection("Grey Bin (Non-Recyclable)", date(2026, 12, 29)), RawCollection("Grey Bin (Non-Recyclable)", date(2027, 1, 5))]
    assert asked[-1].path == "/rest/bin/100000001"
    with pytest.raises(NoCollectionsForAddress):
        barking.fetch(LookupInput("IG11 9ZZ", uprn="100000001"), client=_site(lambda r: {"results": [] if "/bin/" in r.url.path else homes})[0])


# ---- Flintshire

def _row(day, what):
    return (f'<div class="col-md-12 col-lg-12 col-sm-12 col-xs-12"><div class="col-lg-2 col-md-2 col-sm-2"> {day} </div>'
            f'<div class="col-lg-2 col-md-2 col-sm-2">Tuesday</div><div class="col-lg-3 col-md-3 col-sm-3"> {what} </div></div>')


def test_flintshire_reads_each_bin_and_leaves_out_notices():
    page = _row("Date of Collection", "Type of Collection") + _row("29/12/2026", "Black Bin / Food Waste") + _row("05/01/2027", "*New Round* - Tuesday")
    lookup = LookupInput("CH6 9ZZ", uprn="1")
    assert flintshire.fetch(lookup, client=_site(lambda r: page)[0]) == [
        RawCollection("Black Bin", date(2026, 12, 29)), RawCollection("Food Waste", date(2026, 12, 29))]
    with pytest.raises(AdapterError, match="page has changed"):
        flintshire.fetch(lookup, client=_site(lambda r: "<p>Sorry</p>")[0])


def test_flintshires_missing_certificate_is_only_the_middle_of_the_chain():
    import ssl

    ctx = flintshire._tls()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert not ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN


# ---- Thurrock

LIST = "<table>" + "".join(f"<tr><td>{s}</td><td>{d}</td><td>{r}</td></tr>" for s, d, r in (
    ("Mill Road, Orsett", "Tuesday", "B"), ("Mill Road, South Ockendon", "Tuesday", "A"), ("Millbrook, Grays", "Friday", "A"),
    ("Main Road (1-29 only), Grays", "Monday", "A"), ("Main Road (all except 1-29), Grays", "Monday", "B"),
    ("Manor Road (the farm only), Grays", "Friday", "B"), ("Manor Road (all except the farm), Grays", "Friday", "B"))) + "</table>"


def _thurrock(line):
    return thurrock.fetch(LookupInput("RM16 9ZZ", house_number="1", address_line=line), client=_site(lambda r: LIST)[0], today=TODAY)


def test_thurrock_takes_turns_from_the_week_the_council_names():
    got = _thurrock("1 MILL ROAD, SOUTH OCKENDON")
    assert [(c.label, c.date) for c in got if c.date > TODAY][:4] == [
        ("Blue Bin", date(2026, 12, 29)), ("Brown Bin", date(2026, 12, 29)), ("Food Bin", date(2026, 12, 29)),
        ("Green/Grey Bin", date(2027, 1, 5))]
    assert RawCollection("Blue Bin", date(2027, 1, 1)) not in got and _thurrock("1 MANOR ROAD, GRAYS")


@pytest.mark.parametrize("line", ["1 MILL ROAD", "1 MILL, GRAYS", "40 MAIN ROAD, GRAYS", "FLAT 2, 1 MILL ROAD, ORSETT"])
def test_thurrock_never_guesses_which_road(line):
    with pytest.raises(AdapterError):
        _thurrock(line)


# ---- taken from a newer version of the library

def test_the_ones_from_a_newer_library_are_used(monkeypatch):
    specs = {s.module: s for s in load_specs().values()}
    assert newer.COUNCILS <= set(specs)
    assert not specs["AshfieldDistrictCouncil"].needs_browser and "house_number" in specs["GedlingBoroughCouncil"].requires
    assert "uprn" not in specs["NottinghamCityCouncil"].requires | specs["BassetlawDistrictCouncil"].requires
    from app.adapters.newer.BlackburnCouncil import CouncilClass

    monkeypatch.setattr(CouncilClass, "template_method", lambda self, *a, **k: json.dumps(
        {"bins": [{"type": "General waste", "collectionDate": "30/12/2026"}]}))
    assert UKBCDAdapter(specs["BlackburnCouncil"]).fetch_local(LookupInput("BB1 9ZZ", uprn="1")) == [
        RawCollection("General waste", date(2026, 12, 30))]


def test_councils_that_check_for_a_person_arent_asked():
    assert {"E08000037", "E08000024", "E08000030", "E07000123"} <= set(BLOCKED)


# ---- a page with a day and a month but no year

def test_january_isn_t_put_a_year_ago():
    given = [RawCollection("Black Bins", date(2026, 1, 8)), RawCollection("Food Bins", date(2026, 12, 28)),
             RawCollection("Blue Bins", date(2026, 12, 24))]
    assert [i.date for i in ukbcd.over_new_year(given, date(2026, 12, 26))] == \
        [date(2027, 1, 8), date(2026, 12, 28), date(2026, 12, 24)]
    # In January the same page is this year's, and one that hasn't been put right for a few days stays gone
    assert ukbcd.over_new_year(given[:1], date(2026, 1, 12)) == given[:1]


@pytest.mark.parametrize("module, year", [
    ("WestSuffolkCouncil", 1), ("WestOxfordshireDistrictCouncil", 1), ("EppingForestDistrictCouncil", 0)])
def test_only_pages_without_a_year_get_the_next_one(monkeypatch, module, year):
    """An old date with its year on it is an old page: moving it on would make a bin day up."""
    long_ago = date.today() - timedelta(days=340)
    monkeypatch.setattr(ukbcd, "_run_module", lambda spec, lookup: {
        "bins": [{"type": "Black Bins", "collectionDate": f"{long_ago:%d/%m/%Y}"}]})
    spec = next(s for s in load_specs().values() if s.module == module)
    got = UKBCDAdapter(spec)._fetch(LookupInput("IP33 9ZZ", uprn="1"))
    assert [i.date.year for i in got] == [long_ago.year + year]
