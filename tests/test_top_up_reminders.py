"""Reminders mustn't run out: a collection that appears after sign-up (the council publishing
further ahead) gets a reminder from the hourly top-up, without touching ones already booked."""
from datetime import timedelta

from sqlalchemy import select

from app.models import Reminder
from app.services.reminders import top_up_reminders
from tests.test_inbox import slack  # noqa: F401
from tests.test_share_nudge import _on


def test_top_up_books_missing_reminders_only(client, db):
    uid = _on(client)
    db.expire_all()
    rows = db.scalars(select(Reminder).where(Reminder.user_id == uid)).all()
    assert rows
    keep = rows[0].id
    later = rows[1:]
    for r in later:
        db.delete(r)  # as if the calendar only reached the first collection when they joined
    db.commit()
    assert top_up_reminders(db) == len(later)
    db.expire_all()
    ids = {r.id for r in db.scalars(select(Reminder).where(Reminder.user_id == uid))}
    assert keep in ids and len(ids) == len(rows)
    assert top_up_reminders(db) == 0  # nothing left to book


def test_watchdog_flags_gaps_stuck_and_dry(client, db, monkeypatch):
    from app.models import ReminderStatus
    from app.services import inbox, reminders

    sent = []
    monkeypatch.setattr(inbox, "alert_reminder_watchdog", lambda db, g, s, dry: sent.append((len(g), len(s))))
    uid = _on(client)
    db.expire_all()
    first = db.scalars(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at)).first()
    when = first.send_at - timedelta(hours=1)  # an hour before the first reminder is due
    assert reminders.reminder_watchdog(db, now_utc=when) == {"gaps": 0, "stuck": 0, "dry": 0}
    assert sent == []
    db.delete(first)
    db.commit()
    found = reminders.reminder_watchdog(db, now_utc=when)
    assert found["gaps"] == 1 and sent == [(1, 0)]
    reminders.reminder_watchdog(db, now_utc=when + timedelta(minutes=30))
    assert len(sent) == 1  # same problem: not repeated within 6 hours
    top_up_reminders(db)
    db.expire_all()
    r = db.scalars(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at)).first()
    late = r.send_at + timedelta(minutes=30)  # booked, due, never sent
    found = reminders.reminder_watchdog(db, now_utc=late)
    assert found["stuck"] == 1 and r.status == ReminderStatus.scheduled


def test_a_calendar_that_runs_dry_is_a_job_nobody_is_tagged_for(client, db, slack):  # noqa: F811
    from app.models import CollectionEvent
    from app.services import jobs, reminders

    uid = _on(client)
    for e in db.scalars(select(CollectionEvent)):
        db.delete(e)
    for r in db.scalars(select(Reminder).where(Reminder.user_id == uid)):
        db.delete(r)
    db.commit()
    before = len(slack.posts)
    assert reminders.reminder_watchdog(db)["dry"] == 1 and len(slack.posts) == before
    jobs.run_dry(db), jobs.run_dry(db)  # an hour, a deploy, a day later: still the one job
    [job] = jobs.open_jobs(db)
    assert job.scope_id.startswith("quiet:") and "E8" not in job.scope_id
    assert job.diff["title"].endswith("a calendar has run dry") and len(job.diff["who"]) == 1


def test_a_deploy_doesnt_make_the_watchdog_say_it_again(client, db, slack):  # noqa: F811
    from app.models import User
    from app.services import inbox

    user, before = db.get(User, _on(client)), len(slack.posts)
    for _ in range(2):  # the second from a fresh start: nothing remembered but the database
        inbox.alert_reminder_watchdog(db, [(user, user.created_at.date())], [], [])
    assert len(slack.posts) == before + 1 and "<@U0C2FMB5RHD>" in slack.posts[-1]["text"]
