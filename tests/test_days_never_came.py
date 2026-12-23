"""22 and 23 Dec 2026: people finished joining, their days never came, and nobody heard why. The address
search was down and their council needs the exact address; or its lookup only knew days gone by; or there's
no lookup for it at all."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.adapters.base import AdapterError, MissingInput, RawCollection
from app.models import CouncilStatus, Outbox, Property, Snapshot, User
from app.services import geo, jobs, schedule, signup
from app.services.geo import AddressHit

STREET = [AddressHit("1001", "12, ELM ROAD, LONDON, E8 3PB", "12"), AddressHit("1002", "14, ELM ROAD, LONDON, E8 3PB", "14"),
          AddressHit("1003", "12, ELM MEWS, LONDON, E8 3PB", "12A"), AddressHit("1004", "ROSE COTTAGE, ELM ROAD, LONDON, E8 3PB", "ROSE COTTAGE"),
          AddressHit("1005", "FLAT 1, 20, ELM ROAD, LONDON, E8 3PB", "20"), AddressHit("1006", "FLAT 2, 20, ELM ROAD, LONDON, E8 3PB", "20"),
          AddressHit(None, "16, ELM ROAD, LONDON, E8 3PB", "16"), AddressHit("1008", "31, MILLERS LANE, LONDON, E8 3PB", "31"),
          AddressHit("1009", "31 & A HALF, MILLERS LANE, LONDON, E8 3PB", "31 & A HALF")]


@pytest.mark.parametrize("typed,uprn", [
    ("14", "1002"), (" 14 ", "1002"), ("14 Elm Road", "1002"), ("rose cottage", "1004"), ("Flat 2, 20 Elm Road", "1006"),
    ("31 Miller\u2019s Lane", "1008"), ("31 Miller's Lane", "1008"), ("20", None), ("12 Elm", "1001x"), ("1", None), ("99", None), ("16", None), ("", None), (None, None),
])
def test_the_home_somebody_meant(typed, uprn):
    home = geo.find_home(typed, STREET)
    if uprn == "1001x":  # 12 Elm Road or 12 Elm Mews: it could be either
        assert geo.find_home(typed, [STREET[0], AddressHit("1007", "12, ELM MEWS, LONDON", "12 ELM MEWS")]) is None
    else:
        assert (home.uprn if home else None) == uprn


def _next_tuesday():
    return date.today() + timedelta(days=(1 - date.today().weekday()) % 7 or 7)


@pytest.fixture
def council(monkeypatch):
    """Can't be asked without the exact address, like two in three of them."""
    it = SimpleNamespace(asked=[], street=[])

    def fetch(council, prop):
        it.asked.append(prop.uprn)
        if not prop.uprn:
            raise MissingInput("uprn")
        return [RawCollection("Refuse", _next_tuesday() + timedelta(weeks=i)) for i in range(4)]

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    monkeypatch.setattr(geo, "lookup_addresses", lambda pc, paid_ok=True: it.street)
    return it


def _joined(client, db, house, phone="07700900123"):
    uid = client.post("/api/signup/start", json={"postcode": "E8 3PB", "house_number": house}).json()["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": phone, "consent": True})
    user = db.get(User, uid)
    signup.activate(db, user)
    for s in db.scalars(select(Snapshot)):
        s.fetched_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    return user


def test_their_days_come_once_the_address_search_is_back(client, db, council):
    user = _joined(client, db, "14")
    assert signup.chase_calendars(db)["ready"] == 0 and council.asked == [None, None]  # still down
    for s in db.scalars(select(Snapshot)):
        s.fetched_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    db.commit()
    council.street = STREET
    assert signup.chase_calendars(db)["ready"] == 1
    db.expire_all()
    assert (user.property.uprn, user.property.address_line) == ("1002", "14, ELM ROAD, LONDON, E8 3PB")
    assert db.scalar(select(Outbox).where(Outbox.kind == "calendar_ready")).body.startswith("Got them!")


def test_somebody_else_from_that_home_joined_since(client, db, council):
    user = _joined(client, db, "14")
    council.street = STREET
    theirs = schedule.resolve_property(db, "E8 3PB", "1002", "14", "14, ELM ROAD, LONDON, E8 3PB")
    db.commit()
    assert signup.chase_calendars(db)["ready"] == 1
    db.expire_all()
    assert user.property_id == theirs.id and len(db.scalars(select(Property).where(Property.uprn == "1002")).all()) == 1


def test_a_house_that_isnt_on_the_list_is_left_as_typed(client, db, council):
    user = _joined(client, db, "99")
    council.street = STREET[4:6]
    signup.chase_calendars(db)
    db.expire_all()
    assert user.property.uprn is None and user.property.house_number == "99"


def test_a_day_later_whatsapp_wont_take_our_own_words(client, db, council):
    """Their council was down for days: their reminders are booked, and the first one is what tells them."""
    user = _joined(client, db, "14")
    user.last_inbound_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.commit()
    council.street = STREET
    assert signup.chase_calendars(db)["ready"] == 1 and user.bin_settings
    assert not db.scalar(select(Outbox).where(Outbox.kind == "calendar_ready"))


def test_a_lookup_built_after_they_joined(client, db, council):
    user = _joined(client, db, "14")
    council.street = STREET
    user.property.council.status, user.property.council.adapter = CouncilStatus.unsupported, None
    db.commit()
    assert signup.chase_calendars(db)["ready"] == 1
    assert user.property.council.status == CouncilStatus.ok and user.property.council.adapter


def _lookups(monkeypatch, *answers):
    def adapter(items):
        return SimpleNamespace(name="x", spec=SimpleNamespace(needs_uprn=False, needs_postcode=True),
                               fetch=lambda lookup, validate=True: items)

    monkeypatch.setattr(schedule, "_adapters_for", lambda c: [adapter(a) for a in answers])
    monkeypatch.setattr(schedule, "get_settings", lambda: SimpleNamespace(demo_mode=False))
    return schedule.fetch_collections(SimpleNamespace(), SimpleNamespace(postcode="EH12 1AA", uprn=None, house_number="1"))


def test_a_lookup_that_only_knows_days_gone_by_has_failed(monkeypatch):
    old = [RawCollection("Refuse", date.today() - timedelta(days=d)) for d in (50, 36)]
    with pytest.raises(AdapterError, match="its dates have all passed, the last one was"):
        _lookups(monkeypatch, old)
    good = [*old, RawCollection("Refuse", _next_tuesday())]
    assert _lookups(monkeypatch, old, good) == good  # another scraper for that council may know better


def test_yesterdays_date_is_only_a_council_that_hasnt_moved_on_yet(monkeypatch):
    recent = [RawCollection("Refuse", date.today() - timedelta(days=1))]
    assert _lookups(monkeypatch, recent) == recent


def _join(client, monkeypatch, error=None, status=None):
    def fetch(council, prop):
        raise AdapterError(error, retryable=False)

    monkeypatch.setattr(schedule, "fetch_collections", fetch)
    if status:
        real = schedule.get_or_create_council

        def unsupported(db, gss, name):
            c = real(db, gss, name)
            c.status = status
            return c

        monkeypatch.setattr(schedule, "get_or_create_council", unsupported)
    client.post("/api/signup/start", json={"postcode": "E8 3PB", "house_number": "12"})


def test_old_dates_are_a_job(client, db, monkeypatch):
    _join(client, monkeypatch, "its dates have all passed, the last one was 23 Nov 2026")
    [job] = jobs.open_jobs(db, "lookup")
    assert "every date it gives has passed" in job.diff["lines"][0]


def test_a_council_nobody_can_look_up_is_a_job(client, db, monkeypatch):
    """Trafford and Coventry: people there were told we'd send their days, and we had no way to get them."""
    _join(client, monkeypatch, status=CouncilStatus.unsupported)
    [job] = jobs.open_jobs(db, "lookup")
    assert job.diff["title"].endswith("we have no lookup for it") and job.diff["who"] == ["E8"]


def test_one_that_refuses_us_isnt(client, db, monkeypatch):
    monkeypatch.setitem(signup.BLOCKED, "E09000012", "https://example.gov.uk")
    _join(client, monkeypatch, status=CouncilStatus.unsupported)
    assert jobs.open_jobs(db, "lookup") == []
