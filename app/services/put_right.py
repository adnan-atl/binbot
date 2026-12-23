"""
Two ways a stored calendar goes stale without the council's lookup ever saying so, put right before
the hourly top-up books anybody's reminders:

  1. A bin the council's Christmas page says isn't collected that day. Listed by its lookup all the
     same (Hounslow, Dec 2026: garden waste on Wed 30 Dec, in the middle of its two-week break), only
     where the page's entry says the lookup leaves its changes out ("lookup" in app/data/christmas); or
     carried on by us while a lookup was down (Three Rivers: garden waste on Christmas Eve).
  2. Dates we worked out ourselves while a lookup was down, from sums or a page that have changed
     since (Brighton, Dec 2026: Tuesday's bins carried on from Mon 21 Dec, every one a day early).

Residents aren't messaged: nobody has been told about these dates yet, their reminder just follows.
"""
import logging
import threading
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (BinType, ChangeLog, CollectionEvent, Council, Property, Reminder, ReminderStatus, Snapshot,
                        User, UserStatus)
from app.services import holidays

log = logging.getLogger(__name__)

GOING_OUT = timedelta(minutes=2)  # a reminder due this soon is the dispatcher's
_one_at_a_time = threading.Lock()  # it runs when the worker starts and at :20, and they can meet


def drop_not_collected(db: Session, today: date | None = None) -> int:
    today, gone = today or date.today(), []
    for council in db.scalars(select(Council)):
        pages = holidays.pages(council.gss_code)
        if len(pages) != 1:  # not read, or a timetable for each area: we can't tell which is theirs
            continue
        page = pages[0]
        for e, bt, source in db.execute(
                select(CollectionEvent, BinType, Snapshot.source).join(BinType, BinType.id == CollectionEvent.bin_type_id)
                .outerjoin(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                .where(BinType.council_id == council.id, CollectionEvent.date > today)).all():
            kind = page.kind(bt.council_label, bt.category.value)
            if source != "projected" and not page.beats_lookup(kind):
                continue
            moves = (page.moves(kind) or [{}])[0]
            if moves.get(e.date, e.date) is not None or any(to == e.date for to in moves.values()):
                continue
            db.add(ChangeLog(scope="round", scope_id=e.round_key, kind="not_collected",
                             diff={"bin_type_id": bt.id, "date": e.date.isoformat(), "page": page.entry.get("checked")}))
            gone.append((e.round_key, bt.id, e.date))
            db.delete(e)
    db.flush()
    _unbook(db, gone)
    db.commit()
    return len(gone)


def _unbook(db: Session, gone: list[tuple[str, str, date]]) -> None:
    """Off any reminder already booked for it, too. The top-up can't tell: when a calendar just stops
    short it leaves a booking alone, because a page listing less isn't the same as nobody coming.
    Somebody who told us that day themselves keeps it."""
    from app.services.reminders import effective_collections

    for key in {k for k, _, _ in gone}:
        for user in db.scalars(select(User).join(Property, Property.id == User.property_id).where(Property.round_key == key)):
            labels = {s.bin_type_id: s.label for s in user.bin_settings if s.bin_type_id}
            off = {(labels[bt], d) for k, bt, d in gone if k == key and bt in labels}
            off -= {(b["label"], d) for d, bins in effective_collections(db, user).items() for b in bins}
            for r in db.scalars(select(Reminder).where(Reminder.user_id == user.id,
                                                       Reminder.status == ReminderStatus.scheduled,
                                                       Reminder.send_at > datetime.now(timezone.utc) + GOING_OUT)):
                left = [b for b in r.bins if (b["label"], r.collection_date) not in off]
                if not left:
                    db.delete(r)
                elif len(left) < len(r.bins):
                    r.bins = left


def _ours(db: Session, key: str, today: date) -> list[CollectionEvent]:
    return list(db.scalars(select(CollectionEvent).join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                           .where(CollectionEvent.round_key == key, Snapshot.source == "projected",
                                  CollectionEvent.date > today)))


def redo_worked_out(db: Session, today: date | None = None) -> int:
    """Work out again the dates we carried on ourselves. Kept as they were when that gives fewer:
    a round never ends up with less than it had."""
    from app.services.schedule import project_round

    today, redone = today or date.today(), 0
    keys = db.scalars(select(CollectionEvent.round_key).join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                      .join(Property, Property.round_key == CollectionEvent.round_key)
                      .join(User, User.property_id == Property.id)
                      .where(Snapshot.source == "projected", CollectionEvent.date > today,
                             User.status == UserStatus.active).distinct()).all()
    for key in keys:
        prop = db.scalar(select(Property).join(User, User.property_id == Property.id)
                         .where(Property.round_key == key, User.status == UserStatus.active).limit(1))
        old = {(e.bin_type_id, e.date) for e in _ours(db, key, today)}
        try:
            with db.begin_nested() as attempt:
                for e in _ours(db, key, today):
                    db.delete(e)
                db.flush()
                project_round(db, prop, today)
                new = {(e.bin_type_id, e.date) for e in _ours(db, key, today)}
                if new == old or len(new) < len(old):
                    attempt.rollback()
                    continue
        except Exception:  # noqa: BLE001 - one round mustn't stop the others
            log.exception("working %s out again failed", key)
            continue
        redone += 1
    db.commit()
    return redone


def follow_pages(db: Session) -> dict:
    with _one_at_a_time:
        return {"not_collected": drop_not_collected(db), "worked_out_again": redo_worked_out(db)}
