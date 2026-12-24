"""
Is Binjamin all right? One look at everything that could have gone wrong, for after each merge:

    docker exec binny-api-1 python -m app.tools.ops health       or "ops health" in the board's thread

Is what was merged live, is every part of it running, does the site answer, did the last hour's reminders
go and arrive, is anybody who joined stuck. It only reads: on the server the database is told to refuse
anything else. The one thing kept is the worker's own note that it's running (beat), which the worker writes.
"""
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ChangeLog, Outbox, Reminder, ReminderStatus, User, UserStatus
from app.services import jobs

GOOD, BAD, WAIT, NOTE = "✓", "✗", "?", "·"  # WAIT: can't say yet. NOTE: worth knowing, nothing wrong
Line = tuple[str, str]

BEAT = "worker_beat"  # ChangeLog kind, one row: when the worker last ran, and which version it is
QUIET_FOR = timedelta(minutes=3)  # it writes every minute
GOING_LIVE = timedelta(minutes=30)  # tests and a rebuild take about 8, and it waits for reminders (autoupdate.sh)
OVERDUE = timedelta(minutes=5)  # reminders go every minute
STOPPED, NOT_GOING = timedelta(minutes=5), timedelta(minutes=10)  # before somebody's phone goes: an update takes under a minute
JUST_NOW = timedelta(hours=3)  # stuck for longer is on the board already, and would hide what a merge broke
MOVES = Path(__file__).resolve().parents[2] / ".git/logs/HEAD"  # copied into the image (.dockerignore)
GITHUB = "https://api.github.com/repos/adnan-atl/binbot/compare/{}...main"
# Every service in deploy/docker-compose.prod.yml but caddy, which the site check goes through. The worker
# has its beat, and these two can be asked; for the others, Docker only knows the name while it's running.
ASKED = {"scraper": "http://scraper:8100/health", "selenium": "http://selenium:4444/status"}
NAMED = ("api", "worker", "db", "backup", "offsite")


def commit() -> str:
    """The version this container was built from: the last line of git's own record of where the server's
    copy has been. "" when there isn't one."""
    try:
        return MOVES.read_text(encoding="utf-8").splitlines()[-1].split()[1]
    except (OSError, IndexError):
        return ""


def beat(db: Session) -> None:
    """The worker, every minute."""
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == BEAT))
    if row is None:
        row = ChangeLog(scope="job", scope_id="worker", kind=BEAT, diff={})
        db.add(row)
    row.diff = {"at": datetime.now(UTC).isoformat(), "commit": commit()}
    db.commit()


def stopped(db: Session, now: datetime | None = None) -> list[str]:
    """What /api/ready tells the monitor outside the server. Every other alarm of ours is sent by the server
    itself, so none of them can say that it has stopped."""
    now = now or datetime.now(UTC)
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == BEAT))
    late = _count(db, Reminder.status == ReminderStatus.scheduled, Reminder.send_at < now - NOT_GOING,
                  Reminder.user_id.in_(select(User.id).where(User.status == UserStatus.active)))
    return [name for name, bad in (
        ("worker", row is not None and now - datetime.fromisoformat(row.diff["at"]) > STOPPED),
        ("reminders", bool(late))) if bad]


# ---- the server --------------------------------------------------------------------------------

def _get(url: str) -> httpx.Response:
    return httpx.get(url, timeout=8, follow_redirects=True).raise_for_status()


def _running(name: str) -> bool:
    try:
        return bool(socket.gethostbyname(name))
    except OSError:
        return False


def version(now: datetime) -> Line:
    mine = commit()
    if not mine:
        return WAIT, "Version: this copy doesn't say which one it is"
    try:
        said = _get(GITHUB.format(mine)).json()
        newer, files = said["commits"], [f["filename"] for f in said.get("files") or []]
        if said["ahead_by"] == 0:
            return GOOD, f"Version: {mine[:7]}, everything merged is live"
        if files and all(f.startswith("hosted/") for f in files):  # copied in without a rebuild (autoupdate.sh)
            return GOOD, f"Version: {mine[:7]}, and only hosted pages have been merged since"
        merged = datetime.fromisoformat(newer[-1]["commit"]["committer"]["date"])
    except (httpx.HTTPError, KeyError, IndexError, ValueError):
        return WAIT, f"Version: {mine[:7]}. GitHub didn't say whether that's the newest"
    behind, ago = f"Version: {mine[:7]}, not the newest", int((now - merged).total_seconds() // 60)
    if now - merged < GOING_LIVE:
        return WAIT, f"{behind}: the last merge was {ago} minutes ago and is still going live"
    return BAD, f"{behind}: the last merge was {ago} minutes ago. Its tests failed, or it didn't come up"


def parts() -> Line:
    def answers(url: str) -> bool:
        try:
            return bool(_get(url))
        except httpx.HTTPError:
            return False

    with ThreadPoolExecutor(8) as pool:
        up = {**dict(zip(NAMED, pool.map(_running, NAMED))), **dict(zip(ASKED, pool.map(answers, ASKED.values())))}
    down = [name for name, ok in up.items() if not ok]
    return (BAD, f"Not running: {', '.join(down)}") if down else (GOOD, f"Parts: all {len(up)} running")


def worker(db: Session, now: datetime) -> Line:
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == BEAT))
    if row is None:
        return WAIT, "Worker: hasn't said it's running yet. It does within a minute of starting"
    quiet = now - datetime.fromisoformat(row.diff["at"])
    if quiet > QUIET_FOR:
        return BAD, f"Worker: nothing from it for {int(quiet.total_seconds() // 60)} minutes, so no reminders are going"
    if row.diff["commit"] != commit():
        return BAD, f"Worker: running, but on {row.diff['commit'][:7] or 'an unknown version'}, not the site's version"
    return GOOD, "Worker: running, on the same version"


def site() -> Line:
    home = get_settings().public_base_url.rstrip("/")
    try:
        _get(f"{home}/api/health")
        _get(f"{home}/")
    except httpx.HTTPStatusError as e:
        return BAD, f"Site: {home} answers with an error ({e.response.status_code})"
    except httpx.HTTPError:
        return BAD, f"Site: {home} isn't answering"
    return GOOD, f"Site: {home} answers"


# ---- the residents -----------------------------------------------------------------------------

def _names(users: list[User]) -> str:
    return ", ".join(jobs.who(u) for u in users[:5]) + (f" and {len(users) - 5} more" if len(users) > 5 else "")


def _count(db: Session, *where) -> int:
    return db.scalar(select(func.count()).where(*where)) or 0


def reminders(db: Session, now: datetime) -> list[Line]:
    from app.services.reminders import reminder_watchdog

    hour = now - timedelta(hours=1)
    late = db.scalars(select(User).join(Reminder, Reminder.user_id == User.id).where(
        Reminder.status == ReminderStatus.scheduled, Reminder.send_at < now - OVERDUE,
        User.status == UserStatus.active).order_by(Reminder.send_at)).all()
    sent = _count(db, Reminder.sent_at > hour)
    out = [(BAD, f"Reminders: {len(late)} should have gone and haven't. {_names(late)}") if late else
           (GOOD, f"Reminders: {sent} sent in the last hour, none late")]
    due = db.execute(select(func.min(Reminder.send_at), func.count()).join(User, Reminder.user_id == User.id).where(
        Reminder.status == ReminderStatus.scheduled, Reminder.send_at > now, Reminder.send_at < now + timedelta(days=1),
        User.status == UserStatus.active)).one()
    if due[1]:
        first = due[0] if due[0].tzinfo else due[0].replace(tzinfo=UTC)
        out.append((NOTE, f"Next: {due[1]} in the next 24 hours, the first at {first.astimezone(ZoneInfo('Europe/London')):%H:%M}"))
    found = reminder_watchdog(db, now, alert=False)
    if found["gaps"]:
        out.append((BAD, f"Not booked: {found['gaps']} collections in the next two days have no reminder"))
    if found["dry"]:
        out.append((NOTE, f"No bin days: {jobs._n(found['dry'], 'person has', 'people have')} nothing coming up"))
    return out


def delivery(db: Session, now: datetime) -> Line:
    """Everything we send, reminders or not. A report WhatsApp has just made may not be matched to its
    message yet (jobs.undelivered, every 5 minutes)."""
    def failed(since: datetime) -> int:
        return (_count(db, Outbox.created_at > since, Outbox.error.is_not(None))
                + _count(db, ChangeLog.kind == jobs.UNDELIVERED, ChangeLog.detected_at > since))

    hour, day = failed(now - timedelta(hours=1)), failed(now - timedelta(days=1))
    if hour:
        note = db.scalar(select(ChangeLog.diff).where(ChangeLog.kind == jobs.UNDELIVERED).order_by(ChangeLog.detected_at.desc()).limit(1))
        why = note["error"] if note else db.scalar(select(Outbox.error).where(Outbox.error.is_not(None))
                                                   .order_by(Outbox.created_at.desc()).limit(1))
        return BAD, f"Undelivered: {hour} in the last hour. The latest: {jobs.reason(why)}"
    return GOOD, f"Undelivered: none in the last hour, {day} in the last 24"


def joining(db: Session, now: datetime) -> list[Line]:
    stuck, recent = jobs.not_started(db, now), now - JUST_NOW
    fresh = [u for u in stuck if (u.last_active_at if u.last_active_at.tzinfo else u.last_active_at.replace(tzinfo=UTC)) > recent]
    before = [u for u in stuck if u not in fresh]
    new = db.scalars(select(User).where(User.created_at > now - timedelta(days=1), User.phone_e164.is_not(None),
                                        User.status == UserStatus.active).order_by(User.created_at)).all()
    booked = set(db.scalars(select(Reminder.user_id).where(Reminder.status == ReminderStatus.scheduled)))
    without = [u for u in new if u.id not in booked]
    out = [(BAD, f"Sign-ups: {jobs._n(len(fresh), 'person', 'people')} asked to start and aren't on. {_names(fresh)}")
           if fresh else (GOOD, f"Sign-ups: {len(new)} switched on from the last 24 hours, nobody newly stuck")]
    if before:
        out.append((NOTE, f"Stuck since before, on the board: {_names(before)}"))
    if without:
        out.append((NOTE, f"On, with nothing booked yet: {_names(without)}"))
    return out


def board(db: Session) -> list[Line]:
    """Two jobs mean something of ours is down. The rest are only counted: the board has them."""
    rows = jobs.open_jobs(db)
    ours = [r for r in rows if r.scope_id.split(":")[0] in ("backup", "addresses")]
    return [(BAD, r.diff["title"]) for r in ours] + [(NOTE, f"Board: {jobs._n(len(rows), 'open job', 'open jobs')}")]


# ---- all of it ---------------------------------------------------------------------------------

def look(db: Session, now: datetime | None = None) -> list[str]:
    """What needs a look first, then every line. One check breaking doesn't lose the others."""
    now = now or datetime.now(UTC)

    def run(name: str, check: Callable[[], Line | list[Line]]) -> list[Line]:
        try:
            got = check()
        except Exception as e:  # only the kind of error: its text can hold somebody's details
            db.rollback()
            _only_read(db)
            return [(BAD, f"{name}: the check itself broke ({type(e).__name__})")]
        return got if isinstance(got, list) else [got]

    _only_read(db)
    try:
        lines = [*run("Version", lambda: version(now)), *run("Parts", parts), *run("Worker", lambda: worker(db, now)),
                 *run("Site", site), *run("Reminders", lambda: reminders(db, now)),
                 *run("Undelivered", lambda: delivery(db, now)), *run("Sign-ups", lambda: joining(db, now)),
                 *run("Board", lambda: board(db))]
    finally:
        db.rollback()  # and the session can write again
    bad, waiting = (sum(mark == m for mark, _ in lines) for m in (BAD, WAIT))
    if bad:
        top = f"{jobs._n(bad, 'thing needs', 'things need')} a look"
    else:
        top = "Nothing wrong, but not everything could be checked yet" if waiting else "All good"
    return [f"{top}.", *(f"{mark} {said}" for mark, said in lines)]


def _only_read(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET TRANSACTION READ ONLY"))
