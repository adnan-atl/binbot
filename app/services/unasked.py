"""
Never bombard people (Adnan, 23 Dec 2026). A resident gets the welcome, their reminders, and answers
to what they write. Anything else is something they didn't ask for, and there's one limit on all of it
together: UNASKED_A_WEEK messages in any seven days, whoever or whatever sends them.

providers/messaging.py asks why_not() before every send, so the limit holds for a job in the worker, a
ticked reply in Slack and a script run by hand alike. A kind of message nobody has listed here counts as
unasked: a new one has to be let through on purpose.

  - Something about their own bins always goes: a moved date, or what we told them put right ("correction").
  - Once a list has gone, their street's or a relative's, nothing follows to update or correct it.
  - Nobody who has stopped, or left, gets anything but an answer.
"""
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ChangeLog, InboxThread, Outbox, User, UserStatus

# What they signed up for, or an answer to what they've just written or tapped
ALWAYS = frozenset({"reminder", "reply", "welcome", "welcome_more", "signup_nudge"})
OWN_BINS = frozenset({"change", "calendar_ready", "correction"})
LIST = "xmas_list"
AFTER_A_LIST = frozenset({"xmas_family", "share", "xmas_share"})  # not about the list, so these still may
# Sent before the outbox kept count (Outbox.unasked is empty): these were
BEFORE = (LIST, "xmas_family", "share", "xmas_share")

WEEK = timedelta(days=7)
LIST_STANDS = timedelta(days=30)
TOGETHER = timedelta(minutes=2)  # a list is two messages, one after the other
STILL_ANSWERING = timedelta(hours=1)  # a second thought, just after an answer


def answering(db: Session, phone: str, now: datetime) -> bool:
    """Is somebody at the other end waiting for the team, or has only just been answered?"""
    from app.services import jobs

    for thread_id in db.scalars(select(InboxThread.id).where(InboxThread.phone_e164 == phone)).all():
        for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == jobs.JOB, ChangeLog.scope == "job",
                                                      ChangeLog.scope_id == f"reply:{thread_id}"[:64])):
            closed = (row.diff or {}).get("closed")
            if not closed or now - datetime.fromisoformat(closed) < STILL_ANSWERING:
                return True
    return False


def counts(db: Session, phone: str, kind: str, now: datetime | None = None) -> bool:
    """Is this something they didn't ask for?"""
    if kind in ALWAYS or kind in OWN_BINS:
        return False
    return not (kind == "team_reply" and answering(db, phone, now or datetime.now(UTC)))


def why_not(db: Session, phone: str, kind: str, messages: int = 1, now: datetime | None = None) -> str | None:
    """Why this can't go to them, or None when it can. messages: how many it takes, so that something
    in two parts goes whole or not at all."""
    if kind in ALWAYS:
        return None
    now = now or datetime.now(UTC)
    if kind not in OWN_BINS and not counts(db, phone, kind, now):
        return None
    status = db.scalar(select(User.status).where(User.phone_e164 == phone))
    if status is None or status == UserStatus.stopped:
        return "they've stopped their reminders" if status == UserStatus.stopped else "they aren't signed up"
    if kind in OWN_BINS:
        return None
    theirs = (Outbox.to_phone == phone, Outbox.error.is_(None),
              or_(Outbox.unasked.is_(True), Outbox.unasked.is_(None) & Outbox.kind.in_(BEFORE)))
    # A relative's list they asked for isn't followed up either, though their own street's may still come
    lists = theirs if kind == LIST else theirs[:2]
    if kind not in AFTER_A_LIST and db.scalar(select(Outbox.id).where(
            *lists, Outbox.kind == LIST, Outbox.created_at > now - LIST_STANDS,
            Outbox.created_at < now - TOGETHER).limit(1)):
        return "they've had their list, and nothing follows it up"
    had = db.scalar(select(func.count()).select_from(Outbox).where(*theirs, Outbox.created_at > now - WEEK)) or 0
    most = get_settings().unasked_a_week
    if had + messages > most:
        return f"they've had {had} they didn't ask for in the last week, and {most} is the most anybody gets"
    return None
