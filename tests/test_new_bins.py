"""A bin the council starts listing after a resident joined is switched on for them (a Glasgow
resident had Blue and Green; Brown, Grey and Purple appeared a week later and got no reminders)."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models import CollectionEvent, User, UserBinSetting
from app.services import signup


def _start(client, uprn):
    r = client.post("/api/signup/start", json={"postcode": "E8 3PB", "uprn": uprn})
    assert r.status_code == 200, r.text
    return r.json()


def _setup(client, db):
    uid = _start(client, "10000002")["user_id"]
    u = db.get(User, uid)
    key = u.property.round_key
    events = db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == key)).all()
    bt = events[0].bin_type_id
    # The resident joined a week ago, before this bin was on the council's page.
    u.created_at = datetime.now(timezone.utc) - timedelta(days=7)
    for e in events:
        e.first_seen_at = datetime.now(timezone.utc) - (timedelta(days=1) if e.bin_type_id == bt
                                                         else timedelta(days=8))
    for s in db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == uid,
                                                      UserBinSetting.bin_type_id == bt)):
        db.delete(s)
    db.commit()
    db.expire_all()
    return uid, key, bt


def test_a_bin_first_listed_after_joining_is_switched_on(client, db):
    uid, key, bt = _setup(client, db)
    assert signup.add_new_bins(db, key, dry_run=True) and not db.scalar(
        select(UserBinSetting).where(UserBinSetting.user_id == uid, UserBinSetting.bin_type_id == bt))
    added = signup.add_new_bins(db, key)
    db.commit()
    assert [a[0] for a in added] == [uid]
    s = db.scalar(select(UserBinSetting).where(UserBinSetting.user_id == uid,
                                               UserBinSetting.bin_type_id == bt))
    assert s is not None and s.enabled
    assert signup.add_new_bins(db, key) == []  # once only


def test_a_bin_already_listed_when_they_joined_or_switched_off_is_left_alone(client, db):
    uid, key, bt = _setup(client, db)
    # Listed before they joined: left out on purpose at sign-up, stays out.
    for e in db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == key,
                                                      CollectionEvent.bin_type_id == bt)):
        e.first_seen_at = datetime.now(timezone.utc) - timedelta(days=30)
    db.commit()
    assert signup.add_new_bins(db, key) == []
    # A bin they have switched off stays off.
    s = db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == uid)).first()
    s.enabled = False
    db.commit()
    assert signup.add_new_bins(db, key) == [] and not db.get(UserBinSetting, s.id).enabled


def test_a_renamed_bin_or_garden_waste_is_not_added(client, db):
    uid, key, bt = _setup(client, db)
    from app.models import BinType, BinCategory
    cat = db.get(BinType, bt).category
    # They already have this kind of bin under another (old) name: the new one is a rename.
    s = db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == uid)).first()
    old = s.category
    s.category = cat
    db.commit()
    assert signup.add_new_bins(db, key) == []
    s.category = old
    db.get(BinType, bt).category = BinCategory.garden
    db.commit()
    db.expire_all()
    assert signup.add_new_bins(db, key) == []  # garden waste: a paid extra, never added unasked
