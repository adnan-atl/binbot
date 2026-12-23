"""
Is the daily database backup working? The backup container has no internet, so it can't say so
itself: it leaves a `failed` file next to the backups (deploy/docker-compose.prod.yml) and the worker,
which can read them, puts it on the board and tags Adnan. No new backup for over a day says the same,
whatever the reason: the container is stopped, the disk is full.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services import jobs

DAILY = "binny-[0-9]*.sql.gz"  # not one taken by hand
LATE = timedelta(hours=26)  # one is taken every 24
FAILING = timedelta(hours=1)  # it tries again every 15 minutes: a blip mends itself


def check(db: Session, now: datetime | None = None) -> str:
    """The worker, every hour. The job comes off the board when a good backup is made."""
    where = get_settings().backups_dir
    if not where:
        return "off"
    now, folder = now or datetime.now(timezone.utc), Path(where)

    def made(f: Path) -> datetime:
        return datetime.fromtimestamp(f.stat().st_mtime, timezone.utc)

    last = max((made(f) for f in folder.glob(DAILY)), default=None)
    marker = folder / "failed"
    failing = marker.exists() and now - made(marker) > FAILING
    if last is not None and now - last <= LATE and not failing:
        jobs.sync(db, "backup", {})
        return "ok"
    good = f"The last good one is from {last.astimezone(ZoneInfo('Europe/London')):%a %-d %b, %H:%M}." if last \
        else "There isn't a good one on the server."
    jobs.sync(db, "backup", {"backup:daily": {
        "title": "The database backup isn't working", "needs": "adnan",
        "lines": [f"{good} Older ones are being kept. On the server, `docker logs binny-backup-1` says why."]}})
    return "failing" if failing else "late"
