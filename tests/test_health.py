"""One look at whether everything works, for after each merge (services/health.py)."""
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from app.models import ChangeLog, Outbox, Reminder, ReminderStatus, User, UserStatus
from app.services import health, jobs
from app.tools import ops
from tests.test_inbox import _on

NOW = datetime.now(UTC)
MINE = "a" * 40


def compare(*files, ago=5):
    at = (NOW - timedelta(minutes=ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"ahead_by": 1 if files else 0, "files": [{"filename": f} for f in files],
            "commits": [{"commit": {"committer": {"date": at}}}] if files else []}


@pytest.fixture
def server(monkeypatch, db):
    """Everything up, on the newest version."""
    class Server:
        github, stopped, broken = compare(), set(), ""

    def get(url, **_):
        if Server.broken and Server.broken in url:
            raise httpx.ConnectError("no")
        return httpx.Response(200, json=Server.github if "github" in url else {}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(health, "_running", lambda name: name not in Server.stopped)
    monkeypatch.setattr(health, "commit", lambda: MINE)
    health.beat(db)
    return Server


@pytest.fixture
def uid(client, db, midday):
    uid = _on(client)
    db.expire_all()
    return uid


def said(db):
    return health.look(db, datetime.now(UTC))


def test_all_good(db, server, uid):
    lines = said(db)
    assert lines[0] == "All good." and not [x for x in lines[1:] if x[0] in "✗?"], lines
    assert "✓ Version: aaaaaaa, everything merged is live" in lines
    assert "✓ Sign-ups: 1 switched on from the last 24 hours, nobody newly stuck" in lines


@pytest.mark.parametrize("github,mark,words", [
    (compare("app/main.py", ago=4), "?", "still going live"),
    (compare("app/main.py", ago=45), "✗", "didn't come up"),
    (compare("hosted/a.html", ago=45), "✓", "only hosted pages"),
    ({"message": "rate limited"}, "?", "GitHub didn't say"),
])
def test_whether_the_last_merge_is_live(db, server, github, mark, words):
    server.github = github
    line = next(x for x in said(db) if "Version" in x)
    assert line[0] == mark and words in line
    assert (said(db)[0] == "All good.") == (mark == "✓")


def test_a_stopped_part_and_a_site_that_doesnt_answer(db, server):
    server.stopped, server.broken = {"backup"}, "selenium"
    assert "✗ Not running: backup, selenium" in said(db)
    server.stopped, server.broken = set(), "/api/health"
    lines = said(db)
    assert lines[0] == "1 thing needs a look." and any("isn't answering" in x for x in lines)


def test_a_worker_that_stopped_or_stayed_on_the_old_version(db, server):
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == health.BEAT))
    row.diff = {"at": datetime.now(UTC).isoformat(), "commit": "b" * 40}
    db.commit()
    assert any(x.startswith("✗ Worker") and "bbbbbbb" in x for x in said(db))
    row.diff = {"at": (NOW - timedelta(minutes=9)).isoformat(), "commit": MINE}
    db.commit()
    assert any(x.startswith("✗ Worker: nothing from it for") for x in said(db))
    db.delete(row)
    db.commit()
    assert any(x.startswith("? Worker") for x in said(db))


def test_the_worker_keeps_one_note(db, server):
    health.beat(db)
    assert db.scalar(select(func.count()).select_from(ChangeLog).where(ChangeLog.kind == health.BEAT)) == 1


def test_a_reminder_that_hasnt_gone(db, server, uid):
    r = db.scalars(select(Reminder).where(Reminder.user_id == uid)).first()
    r.send_at = NOW - timedelta(minutes=2)
    db.commit()
    assert any("none late" in x for x in said(db))  # the worker has a few minutes
    r.send_at = NOW - timedelta(minutes=9)
    db.commit()
    assert "✗ Reminders: 1 should have gone and haven't. …0123 · Elm Road, E8" in said(db)


def test_the_check_from_outside_hears_about_a_stopped_worker_and_late_reminders(client, db, uid):
    ready = lambda: client.get("/api/ready")
    health.beat(db)
    assert ready().status_code == 200
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == health.BEAT))
    row.diff = {**row.diff, "at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat()}  # an update going live
    r = db.scalar(select(Reminder).where(Reminder.user_id == uid, Reminder.status == ReminderStatus.scheduled))
    r.send_at = datetime.now(UTC) - timedelta(minutes=4)
    db.commit()
    assert ready().status_code == 200
    r.send_at = datetime.now(UTC) - timedelta(minutes=11)
    db.commit()
    assert ready().status_code == 503 and ready().json()["detail"] == "down: reminders"
    row.diff = {**row.diff, "at": (datetime.now(UTC) - timedelta(minutes=6)).isoformat()}
    db.commit()
    assert ready().json()["detail"] == "down: worker, reminders"
    db.get(User, uid).status = UserStatus.stopped  # nobody's waiting for that one
    db.commit()
    assert ready().json()["detail"] == "down: worker"


def test_a_collection_with_no_reminder(db, server, uid, monkeypatch):
    from app.services import reminders

    monkeypatch.setattr(reminders, "reminder_watchdog", lambda *a, **k: {"gaps": 2, "stuck": 0, "dry": 1})
    lines = said(db)
    assert any(x.startswith("✗ Not booked: 2") for x in lines) and any(x.startswith("· No bin days: 1") for x in lines)


def test_what_whatsapp_refused(db, server, uid):
    jobs.note_undelivered(db, "wamid.x", {"code": 131042, "title": "Payment"})
    assert "✗ Undelivered: 1 in the last hour. The latest: there's a problem with paying WhatsApp" in said(db)
    db.delete(db.scalar(select(ChangeLog).where(ChangeLog.kind == jobs.UNDELIVERED)))
    db.add(Outbox(to_phone="+447700900123", body="x", kind="reminder", provider="meta", error="(#131026) no",
                  created_at=NOW - timedelta(hours=3)))
    db.commit()
    assert "✓ Undelivered: none in the last hour, 1 in the last 24" in said(db)


def test_somebody_who_asked_to_start_and_isnt_on(db, server, uid):
    u = db.get(User, uid)
    u.status, u.wa_step, u.last_active_at = UserStatus.pending, "confirm", NOW - timedelta(minutes=20)
    db.commit()
    assert "✗ Sign-ups: 1 person asked to start and aren't on. …0123 · Elm Road, E8" in said(db)
    u.last_active_at = NOW - timedelta(hours=5)  # known about: it mustn't make every check look bad
    db.commit()
    assert "· Stuck since before, on the board: …0123 · Elm Road, E8" in said(db) and said(db)[0] == "All good."


def test_a_backup_that_stopped(db, server):
    jobs.raise_job(db, "backup:daily", "The database backup isn't working", needs="adnan")
    assert "✗ The database backup isn't working" in said(db)


def test_a_check_that_breaks_doesnt_hide_the_others_or_say_whose(db, server, uid, monkeypatch):
    monkeypatch.setattr(jobs, "not_started", lambda *a: {}["+447700900123"])
    lines = said(db)
    assert "✗ Sign-ups: the check itself broke (KeyError)" in lines and any("Board" in x for x in lines)
    assert "7700900123" not in "".join(lines)


def test_it_only_reads(db, server, uid):
    def everything():
        db.expire_all()
        return [[[getattr(r, c.name) for c in m.__table__.columns] for r in db.scalars(select(m).order_by(m.id))]
                for m in (User, Reminder, Outbox, ChangeLog)]

    r = db.scalars(select(Reminder).where(Reminder.user_id == uid)).first()
    r.send_at, r.status = NOW - timedelta(hours=2), ReminderStatus.scheduled
    db.commit()
    before = everything()
    text = "\n".join(ops.READS["health"](db, []))
    assert everything() == before
    assert "7700900123" not in text and "12, " not in text


def test_the_version_comes_from_gits_own_record(tmp_path, monkeypatch):
    moves = tmp_path / "HEAD"
    monkeypatch.setattr(health, "MOVES", moves)
    assert health.commit() == ""
    moves.write_text(f"{'0' * 40} {'b' * 40} A <a@b> 1 +0000\tclone\n{'b' * 40} {MINE} A <a@b> 2 +0000\treset: moving\n")
    assert health.commit() == MINE


def test_every_service_on_the_server_is_looked_at():
    compose = (Path(__file__).parent.parent / "deploy/docker-compose.prod.yml").read_text(encoding="utf-8")
    services = re.findall(r"^  (\w+):$", compose.split("\nservices:")[1].split("\nnetworks:")[0], re.M)
    assert {*health.NAMED, *health.ASKED, "caddy"} == set(services)
