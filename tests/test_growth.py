"""How we're growing: right counts, ideas only with enough people behind them, and nothing about anyone."""
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.services import daily_report
from app.services import growth as g
from app.services.connections import Resident

NOW = datetime(2026, 12, 26, 13, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET", "a-secret")
    monkeypatch.setenv("POSTHOG_PERSONAL_API_KEY", "k")
    monkeypatch.setenv("POSTHOG_PROJECT_ID", "1")
    get_settings.cache_clear()
    monkeypatch.setattr(g, "_found", None)


def home(i, hours, lat=52.0, lng=1.0, by=None):
    return Resident(i, by, True, NOW - timedelta(hours=hours), lat, lng, "ZZ1", "Testshire")


def visits(n, steps, source=g.FACEBOOK, council="", campaign="", app="Other browsers", hours=5):
    return [g.Visitor("", NOW - timedelta(hours=hours), source, campaign, app, council, steps)] * n


@pytest.mark.parametrize("domain, browser, utm, fb, invited, want", [
    ("m.facebook.com", "", "", False, False, g.FACEBOOK),
    ("$direct", "Facebook Mobile", "", False, False, g.FACEBOOK),
    ("$direct", "Chrome", "", True, False, g.FACEBOOK),
    ("m.facebook.com", "", "", True, True, g.INVITE),
    ("com.google.android.gm", "", "", False, False, g.EMAIL),
    ("$direct", "", "customerio", False, False, g.EMAIL),
    ("www.google.com", "", "", False, False, g.SEARCH),
    ("l.wl.co", "", "", False, False, g.WA_LINK),
    ("$direct", "Chrome", "", False, False, g.DIRECT),
    ("", "", "leaflet", False, False, "Leaflet"),
])
def test_where_a_visit_came_from(domain, browser, utm, fb, invited, want):
    assert g.source_of(domain, browser, utm, fb, invited) == want


def test_reads_one_row_a_person_and_leaves_scanners_out(monkeypatch):
    at = NOW.timestamp()
    row = lambda user, country, *steps: [user, at, "m.facebook.com", "Facebook Mobile", "", "", 1, 0, country, "Testshire", *steps]
    asked = []
    monkeypatch.setattr(daily_report, "_hogql", lambda q: asked.append(q) or [
        row("u1", "GB", 1, 1, 1, 1), row("", "US", 0, 0, 0, 0), row("", "ES", 1, 0, 0, 0), row("", "GB", 0, 0, 1, 0)])
    got = g.visitors(NOW - timedelta(days=14), NOW)
    assert [(v.user, v.steps) for v in got] == [("u1", 5), ("", 2), ("", 4)]
    assert "LIMIT" in asked[0]  # PostHog gives 100 rows otherwise


def test_counts_sources_places_and_who_passed_it_on():
    people = [home(f"p{i}", 60 - i, 52 + i * .02) for i in range(5)]  # each about 2 km from the next
    people += [home("lone", 90, 55), home("friend", 80, 56, by="lone"), home("late", 5, 55.001)]
    seen = [g.Visitor(p.id, p.joined, g.FACEBOOK, "", "Other browsers", "Testshire", 5) for p in people if p.id not in ("friend", "p4")]
    f = g.look(people, seen, NOW)
    assert sum((c for _, c in f.days), g.Counter()) == {g.FACEBOOK: 6, g.INVITE: 1, g.UNKNOWN: 1}
    assert [(p.size, p.today) for p in f.places] == [(5, 0)]
    assert (f.settled, f.late) == ([4, 1], 1)
    assert f.shared[g.FACEBOOK] == [1, 1, 1]  # only "lone" has had the three days
    assert f.everyone == [6] * 5


def test_a_leaking_council_is_named_only_when_its_more_than_chance():
    f = g.look([], visits(70, 5, council="Goodshire") + visits(30, 2, council="Goodshire")
               + visits(7, 2, council="Brokenshire") + visits(1, 5, council="Brokenshire") + visits(4, 2, council="Tinyshire")
               + visits(4, 2, council="Unluckyshire") + visits(1, 5, council="Unluckyshire"), NOW)
    idea = next(i for i in f.ideas if "councils" in i.title)
    assert "Brokenshire (1 of 8)" in idea.why and "Tinyshire" not in idea.why and "Unluckyshire" not in idea.why
    assert not any("councils" in i.title for i in g.look([], visits(70, 5, council="A") + visits(30, 2, council="A")
                                                         + visits(6, 5, council="B") + visits(4, 2, council="B"), NOW).ideas)


def test_the_biggest_loss_is_the_step_that_costs_most_joiners():
    f = g.look([], visits(100, 1) + visits(10, 2) + visits(5, 4) + visits(85, 5), NOW)
    assert "opened the site" in f.ideas[0].title and "200 got that far and 100 went no further" in f.ideas[0].why


def test_posts_are_compared_once_they_have_their_own_links():
    good, bad = visits(30, 5, campaign="village"), visits(5, 5, campaign="town") + visits(35, 1, campaign="town")
    titles = [i.title for i in g.look([], good + bad, NOW).ideas]
    assert "Do more like the best post" in titles and "Give each Facebook post its own link" not in titles
    assert "Give each Facebook post its own link" in [i.title for i in g.look([], visits(40, 5), NOW).ideas]


def test_too_few_people_means_no_ideas():
    f = g.look([], visits(5, 1) + visits(3, 5), NOW)
    assert f.ideas == [] and "nothing with enough people" in "\n".join(g.text(f))


def test_the_page_and_the_text_point_at_nobody(client, monkeypatch):
    f = g.look([home(f"user-{i}", 30, 52.123456) for i in range(6)], visits(40, 5, campaign="<b>x"), NOW)
    monkeypatch.setattr(g, "latest", lambda: f)
    r = client.get(f"/check/{g.token()}")
    assert r.status_code == 200 and "noindex" in r.headers["x-robots-tag"] and r.headers["cache-control"] == "no-store"
    said = r.text + "\n".join(g.text(f))
    assert "ZZ1, Testshire" in said and "user-" not in said and "52.12" not in said
    assert "<b>x" not in r.text


def test_the_page_needs_its_link_and_says_when_posthog_is_out(client, monkeypatch):
    monkeypatch.setattr(g, "latest", lambda: g.look([], None, NOW))
    assert "can't be read" in client.get(f"/check/{g.token()}").text
    assert "couldn't be read" in g.text(g.latest())[0]
    monkeypatch.setenv("TURNSTILE_SECRET", "")
    get_settings.cache_clear()
    assert g.token() is None and client.get("/check/None").status_code == 404


def test_a_failed_read_isnt_kept(monkeypatch, db):
    def boom(q):
        raise OSError
    monkeypatch.setattr(daily_report, "_hogql", boom)
    assert g.visitors(NOW, NOW) is None
