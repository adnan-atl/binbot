"""Does a home's calendar agree with its council's own Christmas page? Checked on real calendars from
22 Dec 2026 (christmas_homes.json: council and dates only, one home a council and every one that was
wrong), and on what happens when one date in a right one is changed."""
import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.services import holidays, xmas_check as C

TODAY = date(2026, 12, 22)
HOMES = json.loads((Path(__file__).parent / "christmas_homes.json").read_text(encoding="utf-8"))
LATER = {"timetable": "a_day_later", "categories": {"garden": {"paused": ["2026-12-25", "2027-01-08"]}}}
EARLY = {"timetable": "a_day_early", "categories": {"garden": {}}}


def _d(mmdd):
    return date(2026 if mmdd[:2] in ("11", "12") else 2027, int(mmdd[:2]), int(mmdd[2:]))


def _bins(home):
    return [C.Bin(label, kind, {_d(x) for x in days.split()}) for label, kind, days in home["bins"]]


def _check(entry, *bins, today=TODAY, shows=False):
    read = {"E00000000": {"code": "E00000000", "council": "Test", **entry}}
    return C.check([C.Bin(label, kind, {_d(x) for x in days.split()}) for label, kind, days in bins], "E00000000",
                   today, read, shows)


@pytest.mark.parametrize("home", HOMES, ids=[f"{h['name']}-{i}" for i, h in enumerate(HOMES)])
def test_real_homes(home):
    v = C.check(_bins(home), home["council"], TODAY, shows=home["shows"])
    assert v.state == home["state"], v.why
    assert v.sure or v.why  # whoever looks into it is told what's off


def test_one_wrong_date_in_a_right_calendar_is_caught():
    """The number that matters: how often a street would have been sent a wrong date."""
    tried, through = 0, []
    for home in HOMES:
        page = holidays.pages(home["council"])
        if home["state"] not in (C.OK, C.SO_FAR) or not page or not holidays.has_table(home["council"]):
            continue
        bins = _bins(home)
        for i, b in enumerate(bins):
            if len(b.dates) < 3:
                continue  # one date from a council that only publishes the next: it can't be told
            for day in sorted(d for d in b.dates if TODAY < d <= C.LAST_DAY):
                for shift in (-1, 1, 7):
                    new = day + timedelta(days=shift)
                    if new in b.dates or new <= TODAY:
                        continue
                    wrong = C.Bin(b.label, b.category, b.dates - {day} | {new})
                    tried += 1
                    if C.check([*bins[:i], wrong, *bins[i + 1:]], home["council"], TODAY, shows=home["shows"]).sure:
                        through.append((home["name"], b.label, day.isoformat(), shift))
    assert tried > 300
    assert len(through) <= tried // 100, through


def test_a_calendar_still_on_its_usual_days_differs():
    v = _check(LATER, ("Black bin", "general", "1204 1218 0101 0115"))
    assert v.state == C.DIFFERS
    assert v.why == ["Black bin is down for Fri 1 Jan. The page moves that day to Mon 4 Jan.",
                     "There's a collection on Fri 1 Jan, and the page doesn't say they work that day."]


def test_moved_the_way_the_page_says_agrees():
    assert _check(LATER, ("Black bin", "general", "1204 1218 0104 0115")).state == C.OK
    assert _check(EARLY, ("Black bin", "general", "1217 1223 1231 0107 0114")).state == C.OK


def test_a_stop_in_garden_waste_has_to_be_in_the_calendar_too():
    assert _check(LATER, ("Garden waste", "garden", "1203 1217 1231 0114")).why == [
        "Garden waste is down for Thu 31 Dec. The page has no collection that day."]
    assert _check(LATER, ("Garden waste", "garden", "1203 1217 0114 0128")).state == C.OK


def test_a_page_that_never_mentions_garden_waste_cant_settle_it():
    v = _check({"timetable": "a_day_later"}, ("Food", "food", "1215 1222 1230 0106 0112"), ("Garden waste", "garden", "1231"))
    assert v.state == C.UNSURE and v.why == ["Garden waste: the page doesn't say what happens to garden waste."]


def test_a_council_that_only_publishes_the_next_date():
    # Tue 29 Dec could be Monday's bins, a day late, or Tuesday's, not moved yet
    assert _check(LATER, ("Food", "food", "1229")).state == C.UNSURE
    assert _check(LATER, ("Food", "food", "1229"), shows=True).state == C.SO_FAR  # its lookup has the changes in
    assert _check(LATER, ("Food", "food", "1229"), ("Paper", "paper", "1214 0111")).state == C.SO_FAR  # a Monday home
    assert _check(LATER, ("Food", "food", "1223")).state == C.SO_FAR  # a day nothing moves from


def test_a_home_still_on_its_usual_days_doesnt_show_which_area_its_in():
    """Southend: houses' Tuesday goes to Wed 30 Dec, flats' doesn't move. Tue 29 Dec fits the flats, and
    it's just what a house nobody has moved yet looks like."""
    page = {"areas": {"Houses": {"moves": {"2026-12-25": "2026-12-29", "2026-12-29": "2026-12-30", "2027-01-01": "2027-01-04"}},
                      "Flats": {"timetable": "fridays_to_saturday"}}}
    v = _check(page, ("Refuse", "general", "1208 1215 1222 1229 0105 0112"))
    assert v.state == C.UNSURE and "which one this home is on" in v.why[0]
    assert _check(page, ("Refuse", "general", "1208 1215 1222 1230 0105 0112")).state == C.OK  # it has moved
    assert _check(page, ("Refuse", "general", "1207 1214 1221 1228 0104 0111")).state == C.OK  # Mondays: both say the same


def test_a_page_with_a_timetable_for_each_area():
    page = {"areas": {"North": EARLY, "South": {"timetable": "fridays_to_monday"}}}
    assert _check(page, ("Food", "food", "1211 1218 1224 0102 0108 0115")).state == C.OK
    assert _check(page, ("Food", "food", "1211 1218 1228 0104 0108 0115")).state == C.OK
    assert not _check(page, ("Food", "food", "1211 1218 1229 0105 0108 0115")).sure


def test_a_day_the_page_leaves_open():
    v = _check({"moves": {"2026-12-25": "unknown"}}, ("Food", "food", "1211 1218 1229 0101 0108"))
    assert v.state != C.OK and "not to when for every home" in " ".join(v.why)


def test_a_page_that_says_the_calendar_is_right():
    page = {"calendar": True, "categories": {"garden": {}}}
    assert _check(page, ("Food", "food", "1217 1223 1231 0109 0116")).state == C.OK
    assert _check(page, ("Food", "food", "1217 1225 0101 0109 0116")).state == C.DIFFERS  # nobody works Christmas Day


def test_a_calendar_page_that_says_days_move_isnt_happy_with_the_usual_ones():
    """King's Lynn: "days change from 25 December to 15 January, check your calendar"."""
    page = {"calendar": True, "moves": {d: "unknown" for d in ("2026-12-25", "2026-12-28", "2026-12-29", "2026-12-30",
                                                                "2026-12-31", "2027-01-01", "2027-01-05")}}
    v = _check(page, ("Refuse", "general", "1208 1215 1222 1229 0105 0112"))
    assert v.state == C.UNSURE and v.why == ["Refuse is still down for Tue 29 Dec, and the page says that day moves."]
    assert _check(page, ("Refuse", "general", "1208 1215 1222 1230 0106 0112")).state == C.OK
    assert _check(page, ("Refuse", "general", "1229")).state == C.UNSURE  # nothing to say it's a Tuesday home


def test_a_flat_with_bins_twice_a_week():
    page = {"timetable": "fridays_to_saturday"}
    assert _check(page, ("Refuse", "general", "1215 1218 1222 1226 1229 0102 0105 0108 0112 0115")).state == C.OK
    assert not _check(page, ("Refuse", "general", "1215 1218 1222 1225 1229 0102 0105 0108 0112 0115")).sure


def test_nobody_has_read_its_page():
    assert C.check([C.Bin("Food", "food", {_d("1223")})], "E99999999", TODAY).state == C.UNREAD


def test_every_councils_page_is_sound():
    table = holidays._table()
    assert len(table) > 330
    assert {e["council"]: w for e in table.values() if (w := holidays.unsound(e))} == {}
    assert Counter(e["council"] for e in table.values()).most_common(1)[0][1] == 1
    assert all(holidays.pages(code) for code in table)


def test_every_entry_is_in_the_file_for_its_first_letter_once_and_in_order():
    files = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in holidays.FOLDER.glob("*.json") if p.stem != "_timetables"}
    for letter, entries in files.items():
        names = [e["council"] for e in entries]
        assert names == sorted(names) and {n[0].lower() for n in names} == {letter}, letter
    codes = [e["code"] for entries in files.values() for e in entries]
    assert len(codes) == len(set(codes))


@pytest.mark.parametrize("change, wrong", [
    ({"code": "Elmbridge"}, "council's code"), ({"checked": "yesterday"}, "which page"),
    ({"timetable": "a_week_later"}, "no timetable called"), ({"moves": {"2026-12-25": "28 Dec"}}, "look like 2026-12-25"),
    ({"moves": {"2026-12-25": "2026-11-28"}}, "can't move to"), ({"categories": {"compost": {}}}, "don't know compost"),
    ({"moves": {"2026-12-28": "2026-12-29"}}, "Christmas Day's bins"), ({"fix": 1}, "don't use fix"),
    ({"areas": {"North": {"normal_from": "2027-01-04"}}}, "an area can't have normal_from"),
    ({"categories": {"garden": {"pause": ["2026-12-25", "2027-01-07"]}}}, "only has moves, often, skip and paused"),
])
def test_an_entry_somebody_got_wrong_is_turned_away(change, wrong):
    good = {"code": "E07000999", "council": "Test", "checked": "2026-12-23, test.gov.uk/bins", "moves": {"2026-12-25": "2026-12-28"}}
    assert holidays.unsound(good) == ""
    assert wrong in holidays.unsound({**good, **change})


# ---- bins people typed in ----------------------------------------------------------------------

def test_a_christmas_day_the_page_leaves_open_is_never_the_usual_day(monkeypatch):
    entry = {"code": "E07000999", "council": "Test", "checked": "2026-12-23, test.gov.uk", "moves": {
        "2026-12-25": "unknown", "2026-12-28": "unknown", "2027-01-01": "2027-01-02"}}
    monkeypatch.setattr(holidays, "_table", lambda: {"E07000999": entry})
    assert holidays.council_moves("E07000999", "general") == {"2026-12-25": None, "2027-01-01": "2027-01-02"}


def test_a_brown_bin_with_food_in_it_stops_for_the_food_too():
    food = holidays.council_moves("S12000011", "food")  # East Renfrewshire: garden and food together
    assert food["2026-12-28"] is None and food["2027-01-07"] is None and "2027-01-08" not in food
    assert holidays.council_moves("S12000011", "general")["2026-12-25"] == "2026-12-26"


def test_adur_and_worthing_share_a_lookup_that_leaves_the_garden_stop_out():
    for gss in ("E07000223", "E07000229"):
        assert holidays.pages(gss)[0].beats_lookup("garden") and not holidays.pages(gss)[0].beats_lookup("general")


# ---- a day that could be short of a bin --------------------------------------------------------

CORNWALL = "E06000052"


def _cornwall(today, **bins):
    kinds = {"food": "food", "rubbish": "general", "recycling": "recycling"}
    return C.check([C.Bin(n, kinds[n], {_d(x) for x in days.split()}) for n, days in bins.items()], CORNWALL,
                   today, shows=True)


def test_a_list_stops_where_a_weekly_bin_could_be_missing():
    """23 Dec 2026: two of a resident's family lists went out short. Cornwall gives each bin's next date only, and
    food goes every week."""
    today = date(2026, 12, 23)
    v = _cornwall(today, food="1223", rubbish="1223", recycling="1231")
    assert v.state == C.SO_FAR and v.until == _d("1230")  # Thu 31 Dec went out as recycling alone
    v = _cornwall(today, food="1229", recycling="1229", rubbish="0104")
    assert v.until == _d("0103")  # Mon 4 Jan went out without food


def test_dates_that_show_how_often_a_bin_goes_arent_cut_short():
    today = date(2026, 12, 23)
    # rubbish every other Wednesday: nothing's missing on Thu 31 Dec, and it's back on Wed 6 Jan
    assert _cornwall(today, rubbish="1209 1223", recycling="1202 1216 1231", food="1216 1223 1231").until == _d("0105")
    assert _cornwall(today, rubbish="1209 1223 0106 0120", recycling="1216 1231 0113", food="1223 1231 0106 0113").until == C.LAST_DAY


def test_garden_waste_with_no_dates_has_stopped_for_the_winter():
    v = _check(LATER, ("Food", "food", "1215 1222 1230 0106 0112"), ("Garden", "garden", "1201 1215"))
    assert v.until == C.LAST_DAY


def test_a_calendar_page_and_a_page_nobody_has_read_stop_there_too():
    for entry in ({"calendar": True},):
        assert _check(entry, ("Food", "food", "1229"), ("Paper", "paper", "0105")).until == _d("0103")
        assert _check(entry, ("Food", "food", "1215 1222 1229 0105 0112"), ("Paper", "paper", "0105 0119")).until == C.LAST_DAY
    v = C.check([C.Bin("Food", "food", {_d("1229")}), C.Bin("Paper", "paper", {_d("0105")})], "E00000009", TODAY)
    assert v.state == C.UNREAD and v.until == _d("0104")


def test_a_bins_only_date_can_be_one_the_page_moves_something_to():
    """23 Dec 2026: Brighton brings Thursday 24 Dec forward to Wednesday. Food's only date was that Wednesday,
    so it looked like a bin that never goes again, and Thu 31 Dec was listed as recycling alone."""
    v = C.check([C.Bin("Food", "food", {_d("1223")}), C.Bin("Rubbish", "general", {_d("1230")}),
                 C.Bin("Recycling", "recycling", {_d("1231")})], "E06000043", date(2026, 12, 23))
    assert v.state == C.SO_FAR and v.until == _d("1230")


def test_a_calendar_with_the_changes_in_and_a_break():
    # Wiltshire: garden waste stops from Christmas Day to 6 Jan, and its calendar has every other change in
    def garden(*days):
        b = C.Bin("Garden", "garden", {date.fromisoformat(d) for d in days})
        return C.check([b], "E06000054", date(2026, 12, 23)).state

    assert garden("2027-01-09", "2027-01-22") == "ok"  # Friday's, a day late
    assert garden("2026-12-21", "2027-01-18") == "ok"
    assert garden("2026-12-25", "2027-01-08", "2027-01-22") == "differs"
    assert garden("2026-12-30", "2027-01-13") == "differs"
