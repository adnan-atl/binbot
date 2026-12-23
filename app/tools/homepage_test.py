"""Start, move or stop the home page test (app/services/homepage_test.py), on the server.

    (docker logs binny-api-1; docker logs binny-caddy-1) 2>&1 | docker exec -i binny-api-1 python -m app.tools.homepage_test start
    docker exec binny-api-1 python -m app.tools.homepage_test until 2026-12-27     # that day included
    docker exec binny-api-1 python -m app.tools.homepage_test stop
    docker exec binny-api-1 python -m app.tools.homepage_test page                 # the private page

`start` reads the logs for the addresses of people who've been on the site, and ends at midnight.
"""
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.core.config import get_settings
from app.core.db import session_factory
from app.services import homepage_test

UK = ZoneInfo("Europe/London")


def end_of(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(), UK)


def main(argv: list[str]) -> int:
    what = argv[0] if argv else ""
    if what not in ("start", "until", "stop", "page") or (what == "until" and len(argv) < 2):
        print(__doc__.strip())
        return 1
    if what == "page":
        t = homepage_test.token()
        print(f"{get_settings().public_base_url.rstrip('/')}/check/{t}" if t else "No server key, so no page")
        return 0
    db = session_factory()()
    try:
        if what == "stop":
            homepage_test.stop(db)
            print("stopped: everyone gets the usual page within a minute")
            return 0
        if what == "until" and not homepage_test.running(db):
            print("it isn't on")
            return 1
        day = date.fromisoformat(argv[1]) if what == "until" else datetime.now(UK).date()
        logs = sys.stdin.read() if what == "start" else ""
        s = homepage_test.start(db, logs, end_of(day))
        print(f"on from {s['start']} until {s['until']}, leaving alone {len(s['known'])} addresses")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
