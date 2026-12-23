"""Councils that block lookups but say which bins they collect and how often: somebody joining there
gives their day and the next dates, nothing else (services/basics.py)."""
import re
from datetime import date, timedelta
from pathlib import Path

import pytest

from app.adapters.manual import expand_rule
from app.adapters.registry import BLOCKED
from app.models import BinCategory, User
from app.services import basics, holidays, signup
from app.services.own_days import OFTEN
from app.services.reminders import welcome_parts

HACKNEY, WEST_BERKS = "E09000012", "E06000037"  # the test postcode's council, and the one it plays


@pytest.fixture
def blocked(monkeypatch):
    monkeypatch.setitem(BLOCKED, HACKNEY, "https://example.gov.uk/bin-days")


@pytest.fixture
def known(blocked, monkeypatch):
    monkeypatch.setitem(basics._basics(), HACKNEY, basics._basics()[WEST_BERKS])


def _start(client, uprn="10000002"):
    return client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": uprn}).json()


def test_every_entry_is_a_council_that_blocks_us_and_says_where_it_was_read():
    assert basics._basics() and set(basics._basics()) <= set(BLOCKED)
    for gss, e in basics._basics().items():
        assert ".gov.uk" in e["source"] and e["quote"] and date.fromisoformat(e["checked"])
        assert len({b["category"] for b in e["bins"]}) == len(e["bins"]), gss  # the page has one row a kind
        for b in [*e["bins"], {"category": "garden", **e.get("garden", {"often": "weekly"})}]:
            assert BinCategory(b["category"]) and b["often"] in OFTEN, gss
        assert any(b["often"] != "weekly" for b in e["bins"]), gss  # else there are no dates to ask


def test_the_ones_we_could_not_read_are_left_out():
    # Canterbury, East Renfrewshire, Halton, Gateshead (differs by area), Preston and Walsall
    for gss in ("E07000106", "S12000011", "E06000006", "E08000037", "E07000123", "E08000030"):
        assert basics.quick_start(gss) is None
    assert basics.quick_start(None) is None


def test_west_berkshire_has_its_christmas_changes_and_no_colour_we_guessed():
    q = basics.quick_start(WEST_BERKS)
    assert [(b["label"], b["frequency"]) for b in q["bins"]] == [
        ("Food waste", "weekly"), ("Recycling", "fortnightly"), ("Black bin", "three_weekly")]
    assert q["bins"][2]["moves"]["2026-12-28"] == "2026-12-30"
    assert q["bins"][1]["colour"] is None and q["bins"][2]["colour"] == "black"
    assert q["garden"]["goes_with"] == "recycling" and q["garden"]["moves"]["2027-01-04"] is None


def test_joining_there_gets_the_bins_to_ask_about(client, known):
    j = _start(client)
    assert j["bins"] == [] and j["checker_url"] and len(j["quick"]["bins"]) == 3


def test_a_blocked_council_we_know_nothing_about_has_only_its_link(client, blocked):
    j = _start(client)
    assert j["checker_url"] and j["quick"] is None


def test_other_councils_are_as_they_were(client):
    j = _start(client)
    assert j["bins"] and j["quick"] is None and j["checker_url"] is None


def test_their_answers_become_reminders_and_the_next_home_gets_them(client, known, monkeypatch):
    real = holidays.council_moves
    monkeypatch.setattr(holidays, "council_moves", lambda g, *a, **k: {} if g == HACKNEY else real(g, *a, **k))
    j = _start(client)
    mon = date.today() - timedelta(days=date.today().weekday()) + timedelta(weeks=1)
    r = client.put(f"/api/users/{j['user_id']}/bins", json={"removed": [], "bins": [
        {"label": b["label"], "category": b["category"], "days": ["THU"], "frequency": b["frequency"],
         "anchor": None if b["frequency"] == "weekly" else mon.isoformat(), "moves": {}} for b in j["quick"]["bins"]]})
    black = next(b for b in r.json() if b["label"] == "Black bin")
    dates = [date.fromisoformat(d) for d in black["upcoming"]]
    assert dates[0] == mon + timedelta(days=3) and dates[1] - dates[0] == timedelta(weeks=3)

    second = _start(client, "10000003")
    assert len(second["bins"]) == 3 and second["quick"] is None and second["checker_url"] is None


def test_doing_it_later_is_asked_in_the_chat(client, db, known):
    j = _start(client)
    client.post(f"/api/users/{j['user_id']}/phone", json={"phone": "07700900123", "consent": True})
    user = db.get(User, j["user_id"])
    signup.activate(db, user)  # as their hi on WhatsApp does
    db.commit()
    last = welcome_parts(db, user)[-1]
    assert "Tell me them here" in last and "keep trying" not in last


@pytest.mark.parametrize("design", ["oat", "og"])
def test_both_pages_ask_the_same_and_offer_a_way_out(design):
    page = (Path(__file__).parent.parent / "web" / "designs" / f"{design}.html").read_text()
    assert len(re.findall(r'href="#phone" data-later="1"', page)) == 2  # the quick steps, and typing it all in
    for said in ("When\\'s your bin day?", "We\\'ll do the rest", "+ I pay for garden waste too"):
        assert said in page


def test_the_usual_week_is_the_anchor_even_when_christmas_moves_the_day():
    # What the page sends for "Mon 4 Jan" (Thursday 31 December, moved): the Monday before it
    moves = basics.quick_start(WEST_BERKS)["bins"][1]["moves"]
    assert moves["2026-12-31"] == "2027-01-04"
    got = expand_rule({"days": ["THU"], "frequency": "fortnightly", "anchor": "2026-12-28", "moves": moves},
                      date(2026, 12, 28), 30)
    assert date(2027, 1, 4) in got and date(2026, 12, 31) not in got
