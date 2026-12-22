"""WhatsApp accepts a reminder and only later says it never arrived (a "failed" status on the
webhook). The reminder is marked failed and there's a job on the board (services/jobs.undelivered)."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import ChangeLog, Outbox, Reminder, ReminderStatus, User
from app.services import jobs
from tests.test_inbox import _on, slack  # noqa: F401

NOW = datetime(2026, 12, 23, 20, 0, tzinfo=UTC)
MID = "wamid.reminder"


def report(client, status="failed", mid=MID, code=131026):
    errors = {"errors": [{"code": code, "title": "Message undeliverable",
                          "error_data": {"details": "Unable to deliver message."}}]} if status == "failed" else {}
    r = client.post("/webhooks/meta", json={"entry": [{"changes": [{"field": "messages", "value": {"statuses": [
        {"id": mid, "status": status, "timestamp": "1798056000", "recipient_id": "447700900123", **errors}]}}]}]})
    assert r.status_code == 200


def sent(db, uid, mid=MID, at=NOW - timedelta(hours=1), status=ReminderStatus.sent):
    r = Reminder(user_id=uid, collection_date=at.date() + timedelta(days=1), send_at=at, sent_at=at, status=status,
                 bins=[{"label": "Recycling", "category": "recycling"}], provider_message_id=mid)
    db.add_all([r, Outbox(to_phone="+447700900123", body="Recycling goes out tomorrow", kind="reminder",
                          provider="meta", provider_message_id=mid)])
    db.commit()
    return r


@pytest.fixture
def uid(client, db):
    uid = _on(client)
    db.expire_all()
    return uid


def test_a_reminder_that_never_arrived_is_failed_and_on_the_board(client, db, uid, slack):  # noqa: F811
    r = sent(db, uid)
    messages = db.scalar(select(func.count()).select_from(Outbox))
    report(client)
    assert jobs.undelivered(db, NOW) == 1
    assert r.status == ReminderStatus.failed and r.sent_at is None
    assert "131026" in db.scalar(select(Outbox.error).where(Outbox.provider_message_id == MID))
    [job] = jobs.open_jobs(db)
    assert job.scope_id == "undelivered:131026" and job.diff["who"] == ["…0123 · Elm Road, E8 · for Thu 24 Dec"]
    jobs.show_board(db, NOW)
    said = "\n".join(p["text"] for p in slack.posts)
    assert "*Undelivered reminders: WhatsApp can't reach the number*" in said and "…0123" in said
    assert "7700900123" not in said and "12," not in said and MID not in said
    assert db.scalar(select(func.count()).select_from(Outbox)) == messages  # nothing sent again


def test_the_same_report_twice_is_one_job(client, db, uid):
    sent(db, uid)
    report(client)
    report(client)
    assert db.scalar(select(func.count()).select_from(ChangeLog).where(ChangeLog.kind == jobs.UNDELIVERED)) == 1
    jobs.undelivered(db, NOW)
    report(client)  # and again, once it's been dealt with
    jobs.undelivered(db, NOW)
    [job] = jobs.open_jobs(db)
    assert job.diff["times"] == 1 and len(job.diff["who"]) == 1
    assert not db.scalar(select(ChangeLog).where(ChangeLog.kind == jobs.UNDELIVERED))


def test_a_report_that_beats_the_reminder_being_saved_waits_for_it(client, db, uid):
    report(client)
    assert jobs.undelivered(db, NOW) == 0
    r = sent(db, uid)
    assert jobs.undelivered(db, NOW) == 1 and r.status == ReminderStatus.failed


def test_a_late_sent_report_doesnt_undo_a_failure(client, db, uid):
    r = sent(db, uid)
    report(client)
    report(client, "sent")
    jobs.undelivered(db, NOW)
    report(client, "sent")
    assert jobs.undelivered(db, NOW) == 1 and r.status == ReminderStatus.failed


def test_reports_that_it_arrived_change_nothing(client, db, uid):
    r = sent(db, uid)
    for status in ("sent", "read", "delivered"):
        report(client, status)
    assert jobs.undelivered(db, NOW) == 0 and r.status == ReminderStatus.sent and not jobs.open_jobs(db)


def test_one_they_answered_did_arrive(client, db, uid):
    r = sent(db, uid, status=ReminderStatus.done)
    report(client)
    assert jobs.undelivered(db, NOW) == 0 and r.status == ReminderStatus.done


def test_the_job_goes_once_a_later_reminder_arrives(client, db, uid):
    sent(db, uid)
    report(client)
    jobs.undelivered(db, NOW)
    week = NOW + timedelta(days=7)
    sent(db, uid, mid="wamid.next", at=week)
    assert jobs.undelivered(db, week + timedelta(minutes=5)) == 1  # too soon to know
    assert jobs.undelivered(db, week + timedelta(hours=2)) == 0 and not jobs.open_jobs(db)


def test_someone_who_stopped_isnt_waiting_for_one(client, db, uid):
    sent(db, uid)
    report(client)
    client.post("/api/inbound", json={"phone": "+447700900123", "text": "STOP"})
    db.expire_all()
    assert db.get(User, uid).status.value == "stopped" and jobs.undelivered(db, NOW) == 0


def test_a_problem_with_the_account_is_for_adnan(client, db, uid):
    sent(db, uid)
    report(client, code=131042)
    jobs.undelivered(db, NOW)
    [job] = jobs.open_jobs(db)
    assert job.diff["needs"] == "adnan"


def test_another_message_that_failed_is_recorded_but_isnt_a_job(client, db):
    db.add(Outbox(to_phone="+447700900123", body="hi", kind="reply", provider="meta", provider_message_id="wamid.r"))
    db.commit()
    report(client, mid="wamid.r")
    assert jobs.undelivered(db, NOW) == 0 and not jobs.open_jobs(db)
    assert db.scalar(select(Outbox.error).where(Outbox.provider_message_id == "wamid.r"))
