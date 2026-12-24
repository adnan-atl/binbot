"""
Three ways a stored calendar goes stale without the council's lookup ever saying so, put right
before the hourly top-up books anybody's reminders:

  1. Christmas changes its lookup leaves out (holidays.left_out). Hammersmith's only says "Fridays",
     so two homes were down for Christmas Day (Dec 2026); Hounslow's still had garden waste on Wed 30
     Dec, in the middle of its two-week break. New lookups come in right; this is for what's stored.
  2. A bin we carried on ourselves while a lookup was down, on a day the page says it isn't collected
     (Three Rivers: garden waste on Christmas Eve).
  3. Dates we worked out ourselves while a lookup was down, from sums or a page that have changed
     since (Brighton, Dec 2026: Tuesday's bins carried on from Mon 21 Dec, every one a day early), or
     in a week we've no way of knowing (South Gloucestershire: Thu 31 Dec).

Residents aren't messaged: nobody has been told about these dates yet, their reminder just follows.
"""
import logging
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (BinType, ChangeLog, CollectionEvent, Council, Property, Reminder, ReminderStatus, Snapshot,
                        User, UserStatus)
from app.services import holidays
from app.services.schedule import LEFT_OUT, remember_left_out

log = logging.getLogger(__name__)

GOING_OUT = timedelta(minutes=2)  # a reminder due this soon is the dispatcher's
_one_at_a_time = threading.Lock()  # it runs when the worker starts and at :20, and they can meet
SINCE = date(2026, 11, 30)  # the dates that show which day is a bin's usual one


def put_changes_in(db: Session, today: date | None = None) -> int:
    today, gone = today or date.today(), []
    known = set(db.scalars(select(ChangeLog.scope_id).where(ChangeLog.kind == LEFT_OUT)))
    closed = [date.fromisoformat(d) for d in holidays.CLOSED]
    for council in db.scalars(select(Council)):
        pages = holidays.pages(council.gss_code)
        if len(pages) != 1:  # not read, or a timetable for each area: we can't tell which is theirs
            continue
        homes = (select(CollectionEvent.round_key).join(BinType, BinType.id == CollectionEvent.bin_type_id)
                 .where(BinType.council_id == council.id, CollectionEvent.date > today).distinct())
        if not pages[0].entry.get("lookup"):  # then only one that's down for a day nobody works, or was
            homes = homes.where(or_(CollectionEvent.date.in_(closed), CollectionEvent.round_key.in_(known)))
        for key in db.scalars(homes).all():
            gone += _put_in(db, key, pages[0], today, key in known)
    _unbook(db, gone)
    db.commit()
    return len(gone)


def _put_in(db: Session, key: str, page: "holidays.Page", today: date, known: bool) -> list[tuple[str, str, date]]:
    """One round's. Returns (round, bin, the day it had) for each date that moved or went."""
    stored: dict[BinType, list[CollectionEvent]] = defaultdict(list)
    for e, bt, source in db.execute(
            select(CollectionEvent, BinType, Snapshot.source).join(BinType, BinType.id == CollectionEvent.bin_type_id)
            .outerjoin(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
            .where(CollectionEvent.round_key == key, CollectionEvent.date >= SINCE)).all():
        if source != "projected" or e.date <= today:  # what we work out has the page's changes in
            stored[bt].append(e)
    wrong = holidays.left_out(page, [(page.kind(bt.council_label, bt.category.value),
                                      {e.date for e in events if e.date > today},
                                      {e.date for e in events if e.date <= today})
                                     for bt, events in stored.items()], today, known=known)
    gone, moved = [], []
    for (bt, events), days in zip(stored.items(), wrong):
        # Not one that's there because we moved it: a Monday and Friday bin's Fri 25 Dec, now on Mon 28
        off = [e for e in events if e.date in days and not (e.moved_from and holidays.sent_to(
            page.gss, bt.council_label, bt.category.value, e.moved_from) == e.date)]
        gone += [(key, bt.id, e.date) for e in off]
        moved += [(bt.id, e.date, days[e.date], e.snapshot_id) for e in off]
        for e in off:
            db.delete(e)
    db.flush()
    for bt_id, usual, to, snapshot_id in moved:
        if to is None:
            continue
        there = db.scalar(select(CollectionEvent).where(
            CollectionEvent.round_key == key, CollectionEvent.bin_type_id == bt_id, CollectionEvent.date == to))
        if there is None:
            there = CollectionEvent(round_key=key, bin_type_id=bt_id, date=to, snapshot_id=snapshot_id)
            db.add(there)
        there.moved_from = there.moved_from or usual
        db.flush()
    if moved:
        remember_left_out(db, key, [{"bin_type_id": b, "from": u.isoformat(), "to": to and to.isoformat()}
                                    for b, u, to, _ in moved])
    return gone


def drop_not_collected(db: Session, today: date | None = None) -> int:
    today, gone = today or date.today(), []
    for council in db.scalars(select(Council)):
        pages = holidays.pages(council.gss_code)
        if len(pages) != 1:  # not read, or a timetable for each area: we can't tell which is theirs
            continue
        page = pages[0]
        for e, bt in db.execute(
                select(CollectionEvent, BinType).join(BinType, BinType.id == CollectionEvent.bin_type_id)
                .join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                .where(BinType.council_id == council.id, CollectionEvent.date > today,
                       Snapshot.source == "projected")).all():
            moves = (page.moves(page.kind(bt.council_label, bt.category.value)) or [{}])[0]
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


def _guessed(ours: list[CollectionEvent], gss: str | None) -> set[tuple[str, date]]:
    """The dates we'd no business working out: each bin's from the first day nobody can vouch for."""
    out, stopped = set(), set()
    for e in sorted(ours, key=lambda e: e.date):
        bt = e.bin_type
        if not holidays.says_when(gss, bt.council_label, bt.category.value, e.moved_from or e.date):
            stopped.add(bt.id)
        if bt.id in stopped:
            out.add((bt.id, e.date))
    return out


def redo_worked_out(db: Session, today: date | None = None) -> int:
    """Work out again the dates we carried on ourselves. Kept as they were when that gives fewer: a
    round never ends up with less than it had, apart from any that were a guess."""
    from app.services.schedule import project_round

    today, redone, gone = today or date.today(), 0, []
    keys = db.scalars(select(CollectionEvent.round_key).join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                      .join(Property, Property.round_key == CollectionEvent.round_key)
                      .join(User, User.property_id == Property.id)
                      .where(Snapshot.source == "projected", CollectionEvent.date > today,
                             User.status == UserStatus.active).distinct()).all()
    for key in keys:
        prop = db.scalar(select(Property).join(User, User.property_id == Property.id)
                         .where(Property.round_key == key, User.status == UserStatus.active).limit(1))
        ours = _ours(db, key, today)
        old = {(e.bin_type_id, e.date) for e in ours}
        guessed = _guessed(ours, prop.council.gss_code if prop.council else None)
        try:
            with db.begin_nested() as attempt:
                for e in ours:
                    db.delete(e)
                db.flush()
                # As far ahead as they went, and a few days for a round that turns out to be later
                project_round(db, prop, today, until=max(d for _, d in old) + timedelta(days=6))
                new = {(e.bin_type_id, e.date) for e in _ours(db, key, today)}
                if new == old or len(new) < len(old - guessed):
                    attempt.rollback()
                    continue
                gone += [(key, bt_id, d) for bt_id, d in guessed - new]
        except Exception:  # noqa: BLE001 - one round mustn't stop the others
            log.exception("working %s out again failed", key)
            continue
        redone += 1
    db.flush()
    _unbook(db, gone)
    db.commit()
    return redone


def follow_pages(db: Session) -> dict:
    with _one_at_a_time:
        return {"put_in": put_changes_in(db), "not_collected": drop_not_collected(db),
                "worked_out_again": redo_worked_out(db)}
