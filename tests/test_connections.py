"""The private page of who brought whom: right counts, and nothing that points at anyone."""
import re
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


def test_the_page_shows_no_address_postcode_number_or_exact_spot(db, client):
    uk_map.save_asset(db, "uk_map_svg", b'<svg><path data-gss="E1" data-name="X" d="M0,0 9,0 9,9Z"/></svg>')
    a = person(db, 51.234567, -1.234567, postcode="ZZ1 1AA")
    for _ in range(5):
        person(db, 51.234567, -1.234567, by=a, days=0)  # all in one home
    r = client.get(f"/check/{c.token()}")
    assert r.status_code == 200 and "noindex" in r.headers["x-robots-tag"] and r.headers["cache-control"] == "no-store"
    page = r.text
    assert "6 residents, 5 through someone's link. 1 hotspot." in page
    assert "Growing now: ZZ1, Testshire &amp; Co." in page
    for secret in ("Secret Street", "77", "1AA", "+44", "51.23", a.id, a.referral_code):
        assert secret not in re.sub(r"<(svg|style).*?</\1>", "", page, flags=re.DOTALL), secret
    x, y = uk_map.project(-1.234567, 51.234567)
    assert f'"{x:.1f}"' not in page and f'"{y:.1f}"' not in page and f"M{x:.1f} {y:.1f}" not in page
    assert '<path d="M0,0 9,0 9,9Z"/>' in page


def test_nobody_gets_in_without_the_link(db, client, monkeypatch):
    assert client.get("/check/" + "0" * 32).status_code == 404
    assert client.get("/check/%C3%A9").status_code == 404
    monkeypatch.setenv("TURNSTILE_SECRET", "")
    get_settings.cache_clear()
    assert c.token() is None


def test_an_empty_database_still_gives_a_page(db, client):
    assert "0 residents" in client.get(f"/check/{c.token()}").text
