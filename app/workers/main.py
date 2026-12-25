"""Worker process: runs the monitor jobs on a schedule. `python -m app.workers.main`."""
from datetime import datetime, timedelta, timezone
import logging
from queue import SimpleQueue
import signal
import threading

from apscheduler.schedulers.blocking import BlockingScheduler

from app.core.db import session_factory
from app.services import backups, daily_report, geo, health, jobs, lookup_check, no_days, put_right, saved_days, signup, xmas_lists
from app.services.reminders import purge_unrecognised, send_fallbacks, share_nudges, signup_nudges, top_up_reminders, reminder_watchdog
from app.services.retention import purge_inactive
from app.workers import monitor

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs full request URLs at INFO, API keys in query strings included: warnings only.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)
log = logging.getLogger("worker")


def _with_db(fn):
    def run():
        db = session_factory()()
        try:
            log.info("%s -> %s", fn.__name__, fn(db))
        except Exception:
            log.exception("%s failed", fn.__name__)
        finally:
            db.close()
    return run


def refresh_then_book(db):
    """Refresh calendars, then book reminders for anything new straight away rather than
    waiting for the :20 top-up (a round re-asked at 6pm can have a collection tomorrow)."""
    stats = monitor.refresh_stale(db)
    stats["booked"] = top_up_reminders(db)
    return stats


def follow_then_book(db):
    """What the councils' Christmas pages say first, then a reminder for every collection."""
    return {**put_right.follow_pages(db), "booked": top_up_reminders(db)}


def run(sched) -> None:
    """Run until an update stops this process, and finish what's running first. A container's only process
    ignores being told to stop unless it listens for it, and is killed ten seconds later in the middle of
    whatever it's doing. This starts nothing new, lets what's running finish (a minute at most:
    stop_grace_period in deploy/docker-compose.prod.yml), then stops."""
    told = SimpleQueue()  # the one thing that's safe to use from a signal, wherever it lands

    def stop():
        told.get()
        log.info("stopping: finishing what's running first")
        sched.shutdown()

    stopping = threading.Thread(target=stop, name="stopping", daemon=True)
    stopping.start()
    signal.signal(signal.SIGTERM, lambda *_: told.put(True))
    sched.start()
    stopping.join()  # Python starts no more threads once this one ends, and sending needs them


def main():
    from app.core.errors import init_errors
    from app.services import ask, typed

    init_errors("worker")
    geo.ASKED_BY = "worker"
    sched = BlockingScheduler(timezone="Europe/London")
    sched.add_job(_with_db(monitor.dispatch), "interval", minutes=1, id="dispatch")
    # So "ops health" can tell that this process is running, and on which version
    sched.add_job(_with_db(health.beat), "interval", minutes=1, id="beat", next_run_time=datetime.now(timezone.utc))
    sched.add_job(_with_db(refresh_then_book), "interval", hours=1, id="refresh",
                  next_run_time=datetime.now(timezone.utc))
    # A collection that moved overnight: its residents hear in the morning
    sched.add_job(_with_db(monitor.tell_waiting), "interval", minutes=5, id="moved-overnight")
    # Book any collection that has no reminder yet (calendars grow after sign-up). At once after a
    # deploy too: it may have brought a page or a fix that changes tonight's reminders.
    sched.add_job(_with_db(follow_then_book), "cron", minute=20, id="top-up")
    sched.add_job(_with_db(follow_then_book), "date", id="top-up-now")
    # Residents whose council didn't answer at sign-up: keep asking, message them their days
    sched.add_job(_with_db(signup.chase_calendars), "interval", minutes=10, id="chase")
    # Then check the whole promise held: nothing coming up unbooked, nothing stuck, nobody's
    # calendar run dry. Tags the team in Slack if any of it broke.
    sched.add_job(_with_db(reminder_watchdog), "cron", minute=35, id="watchdog")
    # Questions in the board's thread, for a Claude that can't get to the server
    sched.add_job(_with_db(ask.answer), "interval", minutes=1, id="ask")
    # Everyone's Christmas dates against their council's own page: what disagrees is a job
    sched.add_job(_with_db(jobs.check_everyone), "cron", minute=40, id="dates")
    sched.add_job(_with_db(jobs.check_everyone), "date", id="dates-now",
                  run_date=datetime.now(timezone.utc) + timedelta(minutes=3))
    # Days people typed in themselves, against the council's: what disagrees is a job
    sched.add_job(_with_db(typed.check), "cron", minute=45, id="typed")
    # Mended lookups come off, the board is brought up to date
    sched.add_job(_with_db(jobs.tend), "interval", minutes=5, id="jobs")
    # Somebody waiting for an answer: Claude is woken, and Adnan told once there's one to tick
    sched.add_job(_with_db(jobs.replies), "interval", seconds=30, id="replies")
    # Somebody joined and there are no days for them: Adnan is told, and Claude looks for another way
    sched.add_job(_with_db(no_days.watch), "interval", minutes=1, id="no-days")
    # The daily database backup: a job for Adnan when it stops working
    sched.add_job(_with_db(backups.check), "cron", minute=50, id="backups")
    # Streets' days in the places we want to grow, kept for when their council isn't answering. Done by 02:30
    sched.add_job(_with_db(saved_days.collect), "cron", hour=0, minute=15, id="save-ahead")
    # Every council's lookup, whether or not anybody's there yet: a broken one is a job before a resident meets it
    sched.add_job(_with_db(lookup_check.run), "cron", hour=2, minute=30, id="lookups")
    sched.add_job(_with_db(monitor.health_check), "cron", hour=4, minute=15, id="health")
    sched.add_job(_with_db(monitor.resolve_disputes), "cron", hour=4, minute=45, id="disputes")
    sched.add_job(_with_db(purge_unrecognised), "cron", hour=5, minute=5, id="purge")
    # The day's growth report to #binjamin-analytics, as the day ends (London)
    sched.add_job(_with_db(daily_report.run), "cron", hour=0, minute=0, id="daily_report",
                  misfire_grace_time=3600, coalesce=True)  # still sent if the worker was busy
    sched.add_job(_with_db(purge_inactive), "cron", hour=5, minute=10, id="retention")
    # Sunday evening: people are messaging and planning the week (services/reminders.share_nudges)
    sched.add_job(_with_db(share_nudges), "cron", day_of_week="sun", hour=19, minute=30, id="share")
    sched.add_job(_with_db(signup_nudges), "interval", minutes=3, id="signup-nudge")
    # Over Christmas: the street's bin list, 5 minutes after sign-up, then the family question
    sched.add_job(_with_db(xmas_lists.send_due), "interval", minutes=1, id="xmas-lists")
    sched.add_job(_with_db(send_fallbacks), "interval", seconds=15, id="fallbacks")
    log.info("worker up")
    run(sched)


if __name__ == "__main__":
    main()
