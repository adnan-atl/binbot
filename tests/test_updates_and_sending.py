"""An update can't cost anybody a reminder, or send it twice: it waits while they go out, the worker
finishes what it's sending before it stops, and what's gone is written down as it goes."""
import os
import signal
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import Outbox, Reminder, ReminderStatus, User, UserStatus
from app.providers import messaging
from app.providers.messaging import SendResult
from app.services import inbox, reminders
from app.services.reminders import DAY_BEFORE_TIMES, dispatch_due
from tests.test_share_nudge import _on

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "deploy" / "autoupdate.sh"


class Counting:
    name = "meta"

    def __init__(self, then=None):
        self.to, self.then = [], then

    def send(self, to_phone, body, preview=True):
        self.to.append(to_phone)
        if self.then:
            self.then(self)
        return SendResult(ok=True, message_id=f"wamid.{len(self.to)}")


@pytest.fixture
def evening(client, db, monkeypatch):
    """Seven people with a reminder due at the same moment, sent three at a time."""
    uid = _on(client)
    db.expire_all()
    me = db.get(User, uid)
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    for i in range(6):
        u = User(phone_e164=f"+4477009002{i:02d}", property_id=me.property_id, status=UserStatus.active,
                 reminder_mode=me.reminder_mode, reminder_time=me.reminder_time, referral_code=f"code-{i}")
        db.add(u)
        db.flush()
        db.add(Reminder(user_id=u.id, collection_date=first.collection_date, bins=first.bins, send_at=first.send_at))
    db.commit()
    monkeypatch.setattr(reminders, "LOT", 3)
    monkeypatch.setattr(inbox, "alert_failed_reminders", lambda db, f: None)
    return first.send_at + timedelta(seconds=30)


def _provider(monkeypatch, then=None):
    p = Counting(then)
    monkeypatch.setattr(messaging, "get_provider", lambda: p)
    monkeypatch.setattr(messaging, "SEND_CONCURRENCY", 1)
    return p


def test_everybody_gets_one_however_many_lots_it_takes(db, evening, monkeypatch):
    p = _provider(monkeypatch)
    assert dispatch_due(db, now_utc=evening) == 7
    assert len(p.to) == len(set(p.to)) == 7
    assert dispatch_due(db, now_utc=evening + timedelta(minutes=1)) == 0 and len(p.to) == 7
    assert {r.attempts for r in db.scalars(select(Reminder).where(Reminder.status == ReminderStatus.sent))} == {0}


def test_stopped_part_way_only_the_lot_it_was_on_can_go_again(db, evening, monkeypatch):
    def killed(p):
        if len(p.to) == 5:  # in the second lot
            raise KeyboardInterrupt
    p = _provider(monkeypatch, killed)
    with pytest.raises(KeyboardInterrupt):
        dispatch_due(db, now_utc=evening)
    db.rollback()
    first_lot, p.then = p.to[:3], None
    assert dispatch_due(db, now_utc=evening + timedelta(minutes=1)) == 4
    assert all(p.to.count(phone) == 1 for phone in first_lot)
    assert len(set(p.to)) == 7


def test_nothing_goes_when_it_cant_be_written_down(db, evening, monkeypatch):
    """A full disk: the reminders due can still be read. Sending first and writing after would send
    everybody theirs again every minute until somebody noticed."""
    p = _provider(monkeypatch)
    real = db.commit

    def full():
        raise OSError("No space left on device")
    monkeypatch.setattr(db, "commit", full)
    for minute in range(3):
        with pytest.raises(OSError):
            dispatch_due(db, now_utc=evening + timedelta(minutes=minute))
        db.rollback()
    assert p.to == []
    monkeypatch.setattr(db, "commit", real)
    assert dispatch_due(db, now_utc=evening + timedelta(minutes=4)) == 7


def test_the_same_one_is_never_started_more_than_three_times(db, evening, monkeypatch):
    p, told = _provider(monkeypatch), []
    monkeypatch.setattr(inbox, "alert_failed_reminders", lambda db, f: told.extend(f))
    monkeypatch.setattr(messaging, "_record", lambda *a, **k: 1 / 0)
    for minute in range(3):
        with pytest.raises(ZeroDivisionError):
            dispatch_due(db, now_utc=evening + timedelta(minutes=minute))
    for minute in range(3, 6):
        assert dispatch_due(db, now_utc=evening + timedelta(minutes=minute)) == 0
    assert {p.to.count(phone) for phone in p.to} == {3} and len(set(p.to)) == 7
    assert len(told) == 7  # each of them once


def test_one_lot_going_wrong_doesnt_cost_the_others_theirs(db, evening, monkeypatch):
    p = _provider(monkeypatch)
    real, bad = messaging._record, db.scalar(select(User).where(User.phone_e164 == "+447700900203")).phone_e164

    def record(db, p, to_phone, *a, **k):
        return 1 / 0 if to_phone == bad else real(db, p, to_phone, *a, **k)
    monkeypatch.setattr(messaging, "_record", record)
    with pytest.raises(ZeroDivisionError):  # still heard about
        dispatch_due(db, now_utc=evening)
    db.expire_all()
    assert len(set(p.to)) == 7
    assert db.scalars(select(Reminder.status).where(Reminder.send_at <= evening)).all().count(ReminderStatus.sent) >= 4


def test_somebody_who_stops_while_the_others_go_out_isnt_sent_theirs(db, evening, monkeypatch):
    last = db.scalars(select(Reminder).where(Reminder.send_at <= evening).order_by(Reminder.send_at, Reminder.id)).all()[-1]

    def stops(p):
        if len(p.to) == 1:
            db.get(User, last.user_id).status = UserStatus.stopped
    p = _provider(monkeypatch, stops)
    assert dispatch_due(db, now_utc=evening) == 6
    assert db.get(User, last.user_id).phone_e164 not in p.to
    assert db.scalar(select(Outbox).where(Outbox.to_phone == db.get(User, last.user_id).phone_e164,
                                          Outbox.kind == "reminder")) is None


def test_the_worker_finishes_what_its_sending_before_it_stops():
    code = """
import time
from concurrent.futures import ThreadPoolExecutor
from apscheduler.schedulers.blocking import BlockingScheduler
from app.workers.main import run
def sending():
    print("sending", flush=True)
    time.sleep(1)
    with ThreadPoolExecutor(2) as pool:  # the next lot, sent as send_template_batch does
        list(pool.map(lambda n: print("sent", flush=True), [1]))
sched = BlockingScheduler()
sched.add_job(sending, "date")
sched.add_job(lambda: print("something new", flush=True), "interval", seconds=0.7)
run(sched)
print("stopped", flush=True)
"""
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, cwd=ROOT)
    assert p.stdout.readline() == "sending\n"
    p.send_signal(signal.SIGTERM)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=20)
    assert out.splitlines() == ["sent", "stopped"] and p.returncode == 0


def test_the_server_gives_the_worker_the_time():
    yaml = pytest.importorskip("yaml")
    c = yaml.safe_load((ROOT / "deploy" / "docker-compose.prod.yml").read_text())
    assert c["services"]["worker"]["stop_grace_period"] == "1m"


@pytest.fixture
def server(tmp_path):
    """The real script against a copy of the repository, with stand-ins for Docker and the clock.
    Says whether the new version went live."""
    def git(*a, cwd):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *a], cwd=cwd,
                              capture_output=True, text=True, check=True).stdout.strip()

    origin, home, fakes, tmp = (tmp_path / n for n in ("origin", "home", "bin", "tmp"))
    for d in (origin, home, fakes, tmp):
        d.mkdir()
    git("init", "-q", "-b", "live", cwd=origin)
    (origin / "deploy").mkdir()
    (origin / "deploy" / ".env.production").write_text("")
    # Its lock and notes go in /tmp: here, one of its own, so tests running at once don't meet
    (origin / "deploy" / "autoupdate.sh").write_text(SCRIPT.read_text().replace("/tmp/", f"{tmp}/"))
    git("add", "-A", cwd=origin)
    git("commit", "-qm", "one", cwd=origin)
    git("clone", "-q", str(origin), str(home / "binbot"), cwd=tmp_path)
    (origin / "new").write_text("x")
    git("add", "-A", cwd=origin)
    git("commit", "-qm", "two", cwd=origin)
    (fakes / "docker").write_text(f'#!/bin/sh\necho "$@" >> {tmp}/docker\ncase "$*" in *services*) echo api;; esac\n')
    (fakes / "date").write_text('#!/bin/sh\ncase "$*" in *%H*) echo "$HH";; *%M*) echo "$MM";; esac\n')
    for f in fakes.iterdir():
        f.chmod(0o755)

    def run(at, **env):
        before = git("rev-parse", "HEAD", cwd=home / "binbot")
        hh, mm = at.split(":")
        said = subprocess.run(["bash", str(home / "binbot" / "deploy" / "autoupdate.sh")], capture_output=True, text=True, check=False,
                              env={**os.environ, "PATH": f"{fakes}:{os.environ['PATH']}", "HOME": str(home), "HH": hh, "MM": mm, **env})
        assert said.returncode == 0, said.stderr
        live = git("rev-parse", "HEAD", cwd=home / "binbot") != before
        assert live == ("up -d --build" in (tmp / "docker").read_text())
        return live
    return run


@pytest.mark.parametrize("at", ["14:50", "15:00", "15:59", "16:04", "20:55", "21:04"])
def test_an_update_waits_while_reminders_go_out(server, at):
    assert server(at) is False
    assert server(at[:3] + "08" if at[3:] < "50" else f"{int(at[:2]) + 1}:05") is True  # and then goes by itself


@pytest.mark.parametrize("at", ["08:58", "09:01", "14:49", "15:05", "17:49", "21:05", "21:55", "23:00"])
def test_the_rest_of_the_day_it_goes_at_once(server, at):
    assert server(at) is True


def test_something_urgent_can_go_by_hand(server):
    assert server("17:59", BINJAMIN_UPDATE_NOW="1") is True


def test_the_wait_covers_every_time_a_reminder_can_be_set_for(server):
    """If somebody can pick another time one day, the script has to know about it."""
    assert [t for t, _ in DAY_BEFORE_TIMES] == [f"{h}:00" for h in range(16, 22)]
    assert server("16:02") is False  # 4pm in winter, 5pm in summer
