"""A one-off collection (Richmond's Christmas tree day, 4 Jan) doesn't make a round look covered.
Richmond lists only the next collection plus that one-off; the round's last date read as 4 Jan,
so nothing was re-asked or projected and the watchdog flagged a resident with no dates ahead."""
from datetime import date, timedelta

from sqlalchemy import delete, select

from app.models import CollectionEvent, User
from app.services.schedule import last_regular_dates
from app.workers import monitor


def _round(client, db):
    r = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": "10000002"})
    assert r.status_code == 200, r.text
    u = db.get(User, r.json()["user_id"])
    key = u.property.round_key
    bins = sorted({e.bin_type_id for e in db.scalars(
        select(CollectionEvent).where(CollectionEvent.round_key == key))})
    assert len(bins) >= 2
    db.execute(delete(CollectionEvent).where(CollectionEvent.round_key == key))
    today = date.today()
    for d in (today - timedelta(days=14), today - timedelta(days=7), today):
        db.add(CollectionEvent(round_key=key, bin_type_id=bins[0], date=d))
    db.add(CollectionEvent(round_key=key, bin_type_id=bins[1], date=today + timedelta(days=28)))
    db.commit()
    return u, key, bins, today


def test_a_one_off_date_is_not_the_rounds_last_date(client, db):
    u, key, bins, today = _round(client, db)
    assert last_regular_dates(db, [key]) == {key: today}
    assert monitor._last_date(db, key) == today


def test_the_regular_bins_are_carried_forward(client, db):
    u, key, bins, today = _round(client, db)
    assert monitor.keep_going(db, u.property, today) > 0
    ahead = db.scalars(select(CollectionEvent.date).where(
        CollectionEvent.round_key == key, CollectionEvent.bin_type_id == bins[0],
        CollectionEvent.date > today)).all()
    assert today + timedelta(days=7) in ahead


def test_a_round_with_only_one_off_dates_still_has_a_last_date(client, db):
    u, key, bins, today = _round(client, db)
    db.execute(delete(CollectionEvent).where(CollectionEvent.round_key == key,
                                             CollectionEvent.bin_type_id == bins[0]))
    db.commit()
    assert last_regular_dates(db, [key]) == {key: today + timedelta(days=28)}
