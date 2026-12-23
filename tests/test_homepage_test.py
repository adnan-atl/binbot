"""Half of new visitors get og for a while; anyone who's been before keeps the usual page."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.core import guard
from app.core.config import get_settings
from app.main import app
from app.models import Asset
from app.services import daily_report, homepage_test as ht

PHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Safari/604.1"
LOGS = '''INFO:     198.51.100.7:0 - "GET / HTTP/1.1" 200 OK
INFO:     2001:db8:1:2:aaaa::1:0 - "GET /?ref=abcd HTTP/1.1" 200 OK
INFO:     198.51.100.99:0 - "POST /webhooks/whatsapp HTTP/1.1" 200 OK
{"level":"error","request":{"remote_ip":"198.51.100.8","remote_port":"1","method":"POST"}}
INFO  [alembic] something else 10:35:26'''


@pytest.fixture
def on(db, monkeypatch):
    monkeypatch.setenv("HOME_DESIGN", "oat")
    monkeypatch.setenv("TURNSTILE_SECRET", "a-secret")
    get_settings.cache_clear()
    ht.forget_cached()
    ht.start(db, LOGS, datetime.now(timezone.utc) + timedelta(hours=6))
    yield
    ht.forget_cached()


def visit(ip, path="/", agent=PHONE):
    return TestClient(app, client=(ip, 0)).get(path, headers={"user-agent": agent}).text


def side(page):
    return re.search(r"var DESIGN = '(\w+)'", page)[1], re.search(r"var HOME_TEST = (.*?);", page)[1]


def test_new_visitors_are_split_in_half_and_keep_their_page(on):
    seen = {f"203.0.{i // 250}.{i % 250 + 1}": None for i in range(400)}
    for ip in seen:
        seen[ip] = ht.page_for(ip, PHONE)
    assert set(seen.values()) == {"og", "oat"} and 150 < list(seen.values()).count("og") < 250
    og, oat = (next(ip for ip, p in seen.items() if p == want) for want in ("og", "oat"))
    for _ in range(2):
        assert side(visit(og)) == ("og", '"og"') and side(visit(oat)) == ("oat", '"oat"')
    assert side(visit(og, "/?ref=abcd")) == ("og", '"og"')  # a resident's share link
    assert side(visit(og, "/faqs")) == ("og", '"og"')
    assert '<link rel="canonical"' in visit(og) and "{{" not in visit(og)
    # opening the preview itself isn't part of the test
    assert side(visit(og, "/d/og")) == ("og", "null")


def test_whoever_has_been_before_stays_where_they_were(on):
    for ip in ("198.51.100.7", "198.51.100.8", "2001:db8:1:2:bbbb::9", "::ffff:198.51.100.7"):
        assert ht.page_for(ip, PHONE) is None, ip
    assert side(visit("198.51.100.7")) == ("oat", "null")
    assert ht.page_for("198.51.100.99", PHONE) is not None  # WhatsApp calling us isn't a visit


def test_search_engines_previews_and_our_own_connections_get_the_usual_page(on, monkeypatch):
    for agent in ("Googlebot/2.1", "WhatsApp/2.23", "facebookexternalhit/1.1", "curl/8", ""):
        assert ht.page_for("203.0.113.1", agent) is None, agent
    monkeypatch.setenv("RATE_LIMIT_ALLOW", "203.0.113.0/24")
    get_settings.cache_clear()
    assert guard.allowlisted("203.0.113.1")
    assert {side(visit(f"203.0.113.{i}")) for i in range(1, 12)} == {("oat", "null")}


def test_only_codes_are_kept_and_they_go_when_it_ends(on, db, monkeypatch):
    kept = db.get(Asset, ht.NAME).data.decode()
    assert "198.51" not in kept and "2001:db8" not in kept and len(ht.current()["known"]) == 3
    ht.start(db, "", datetime.now(timezone.utc) + timedelta(days=2))  # a later end keeps the list
    assert len(ht.current()["known"]) == 3
    ht.stop(db)
    assert ht.page_for("203.0.113.1", PHONE) is None and not ht.current()["known"]


def test_it_ends_by_itself(on, db):
    state = ht._read(db)
    ht._write(db, {**state, "until": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
    assert {side(visit(f"203.0.113.{i}")) for i in range(1, 12)} == {("oat", "null")}
    db.expire_all()
    assert ht._read(db)["known"] == []


def test_off_until_started_and_the_usual_page_when_the_database_is_down(client, on, db, monkeypatch):
    def boom():
        raise RuntimeError("no database")

    ht.forget_cached()
    monkeypatch.setattr(ht, "session_factory", boom)
    assert side(visit("203.0.113.1")) == ("oat", "null")
    monkeypatch.undo()
    db.delete(db.get(Asset, ht.NAME))
    db.commit()
    ht.forget_cached()
    assert ht.page_for("203.0.113.1", PHONE) is None


def rows(page, n, device="iPhone", zone="Europe/London", gap=3600, start=0, steps=(1, 1, 1), invited=0):
    return [[page, start + i * gap, zone, device, invited, *steps] for i in range(n)]


def results(og, oat):
    def fake(q):
        if "reminders_switched_on" in q:
            return [["og", og[1], og[1]], ["oat", oat[1], oat[1]]]
        assert "LIMIT" in q  # PostHog gives 100 rows otherwise
        return rows("og", og[0]) + rows("oat", oat[0])
    return fake


def test_scanners_and_somebody_refreshing_dont_count(on, monkeypatch):
    got = (rows("oat", 9, gap=1, steps=(0, 0, 0)) + rows("oat", 1, start=20, steps=(1, 0, 0))  # one phone, ten times
           + rows("og", 5, "scanner", "America/Los_Angeles") + rows("og", 1, "Pixel", steps=(1, 1, 0), invited=1)
           + rows("", 3))
    monkeypatch.setattr(daily_report, "_hogql", lambda q: [] if "reminders_switched_on" in q else got)
    n = ht.numbers(ht.current())
    assert n["oat"] == {"visits": [1, 1], "postcode": [1, 1], "days": [0, 0], "number": [0, 0], "on": [0, 0]}
    assert n["og"] == {"visits": [1, 0], "postcode": [1, 0], "days": [1, 0], "number": [0, 0], "on": [0, 0]}
    assert (n["again"], n["abroad"], n["left_out"]) == (9, 5, 3)


@pytest.mark.parametrize("og, oat, says", [
    ((150, 60), (150, 20), "Too early to call"),
    ((300, 60), (300, 55), "No clear winner"),
    ((300, 90), (300, 45), "og converts better"),
    ((300, 45), (300, 90), "The current page converts better"),
])
def test_the_private_page_says_who_is_ahead_only_when_it_is_sure(on, client, monkeypatch, og, oat, says):
    monkeypatch.setattr(daily_report, "_hogql", results(og, oat))
    r = client.get(f"/check/{ht.token()}")
    assert r.status_code == 200 and says in r.text and "noindex" in r.headers["x-robots-tag"]
    assert r.headers["cache-control"] == "no-store" and "198.51" not in r.text


def test_the_private_page_needs_its_link(on, client, monkeypatch):
    assert client.get("/check/guess").status_code == 404
    assert client.get("/check/%C3%A9").status_code == 404
    assert "/check" not in client.get("/robots.txt").text  # not even mentioned
    monkeypatch.setenv("TURNSTILE_SECRET", "")
    get_settings.cache_clear()
    assert ht.token() is None and client.get("/check/None").status_code == 404


def test_the_page_says_so_when_posthog_cant_be_read(on, client, monkeypatch):
    def boom(q):
        raise RuntimeError("PostHog is down")

    monkeypatch.setattr(daily_report, "_hogql", boom)
    assert "can't be read" in client.get(f"/check/{ht.token()}").text


def test_the_nightly_report_counts_the_test_as_binjamin_uk(monkeypatch):
    asked = []
    monkeypatch.setenv("POSTHOG_PERSONAL_API_KEY", "k")
    monkeypatch.setenv("POSTHOG_PROJECT_ID", "1")
    get_settings.cache_clear()
    monkeypatch.setattr(daily_report, "_hogql", lambda q: asked.append(q) or [])
    now = datetime.now(timezone.utc)
    daily_report.posthog_day(now - timedelta(days=1), now)
    assert any("home_test" in q and "'oat'" in q and "$pageview" in q for q in asked)
    assert any("signup_home_test" in q and "'oat'" in q for q in asked)
