"""The private page of who brought whom: right counts, and nothing that points at anyone."""
from datetime import UTC, datetime, timedelta

import pytest

from app.core.config import get_settings
from app.models import Council, Property, User, UserStatus
from app.services import connections as c
from app.services import uk_map


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET", "a-secret")
    get_settings.cache_clear()
    monkeypatch.setattr(c, "_page", None)


def person(db, lat, lng, by=None, postcode="ZZ1 1AA", status=UserStatus.active, days=5, **more):
    n = db.query(User).count()
    council = db.query(Council).filter_by(gss_code="E1").first() or Council(gss_code="E1", name="Testshire & Co")
    p = Property(postcode=postcode, house_number="77", address_line="77 Secret Street", lat=lat, lng=lng, council=council)
    u = User(phone_e164=f"+4477009{n:05d}", property=p, referral_code=f"code{n}", status=status,
             referred_by_id=by.id if by else None, consent_at=datetime.now(UTC) - timedelta(days=days), **more)
    db.add_all([council, p, u])
    db.commit()
    return u


def test_hotspots_come_from_where_people_live_not_from_links(db):
    for i in range(5):  # a row of homes, each within a kilometre of the next but not of the last
        person(db, 52 + i * .008, 1.0)
    for i in range(4):  # one short
        person(db, 53, 1.0)
    spots = c.hotspots(c.residents(db))
    assert [len(g) for g in spots] == [5]
    assert not any(r.by for r in spots[0])


def test_chains_count_everyone_down_the_line_and_survive_a_loop(db):
    a = person(db, 52, 0)
    b = person(db, 53, 0, by=a)
    person(db, 54, 0, by=b)
    gone = person(db, 55, 0, status=UserStatus.stopped)  # stopped, but the person they brought is still here
    person(db, 55.5, 0, by=gone)
    x = person(db, 50, 0)
    y = person(db, 50, 0, by=x)
    x.referred_by_id = y.id
    db.commit()
    people = c.residents(db)
    assert [(s.id, len(got)) for s, got in c.chains(people)] == [(a.id, 2), (gone.id, 1)]
    assert sum(r.on for r in people) == 6


def test_people_who_never_switched_on_and_sample_homes_are_left_out(db):
    person(db, 52, 0, status=UserStatus.pending)
    person(db, 52, 0, lookup_source="seed")
    person(db, None, None)
    assert c.residents(db) == []


def test_the_page_gives_away_no_address_postcode_number_or_exact_spot(db, client):
    uk_map.save_asset(db, "uk_map_svg", b'<svg><path data-gss="E1" data-name="X" d="M0,0 9,0 9,9Z"/></svg>')
    a = person(db, 51.234567, -1.234567, postcode="ZZ1 1AA")
    for _ in range(5):
        person(db, 51.234567, -1.234567, by=a, days=0)  # all in one home
    r = client.get(f"/check/{c.token()}")
    assert r.status_code == 200 and "noindex" in r.headers["x-robots-tag"] and r.headers["cache-control"] == "no-store"
    assert "M0,0 9,0 9,9Z" in r.text and "__" not in r.text
    d = client.get(f"/check/{c.token()}?data=1")
    assert d.headers["cache-control"] == "no-store" and d.text in r.text
    found = d.json()
    assert found["places"] == ["ZZ1, Testshire & Co"]
    [spot] = found["spots"]
    assert spot["name"] == "ZZ1, Testshire & Co" and sorted(spot["who"]) == list(range(6)) and spot["fresh"] == 5
    x, y = uk_map.project(-1.234567, 51.234567)
    assert {tuple(p[:2]) for p in found["people"]} == {tuple(round(v, 1) for v in uk_map.project(-1.245, 51.23))}
    assert (round(x, 1), round(y, 1)) not in {tuple(p[:2]) for p in found["people"]}
    # a person is seven small whole numbers and a square, nothing else
    assert all(len(p) == 7 and all(isinstance(v, int) for v in p[2:]) for p in found["people"])
    for secret in ("Secret", "1AA", "+44", "51.23", a.id, a.referral_code, a.consent_at.strftime("%H:%M:%S")):
        assert secret not in d.text, secret


def test_a_name_cannot_break_out_of_the_page(db):
    person(db, 52, 0)
    db.query(Council).one().name = "</script><script>alert(1)"
    db.commit()
    page = c.render(c.data(c.residents(db), datetime.now(UTC)), "")
    assert "alert(1)" in page and "<script>alert(1)" not in page


def test_days_are_counted_in_uk_time(db):
    u, v = person(db, 52, 0), person(db, 53, 0)
    u.consent_at = datetime(2026, 7, 1, 22, 59, tzinfo=UTC)
    v.consent_at = datetime(2026, 7, 1, 23, 1, tzinfo=UTC)  # already 2 July here
    db.commit()
    found = c.data(c.residents(db), datetime(2026, 7, 3, 12, tzinfo=UTC))
    assert found["start"] == "2026-07-01" and found["days"] == 2
    assert sorted(p[3] for p in found["people"]) == [0, 1]


def test_nobody_gets_in_without_the_link(db, client, monkeypatch):
    assert client.get("/check/" + "0" * 32).status_code == 404
    assert client.get("/check/" + "0" * 32 + "?data=1").status_code == 404
    assert client.get("/check/%C3%A9?data=1").status_code == 404
    monkeypatch.setenv("TURNSTILE_SECRET", "")
    get_settings.cache_clear()
    assert c.token() is None


def test_an_empty_database_still_gives_a_page(db, client):
    assert client.get(f"/check/{c.token()}").status_code == 200
    assert client.get(f"/check/{c.token()}?data=1").json()["people"] == []
