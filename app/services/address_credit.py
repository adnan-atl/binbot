"""
How many paid address searches are left, said while there's still time to buy more.

23 Dec 2026: Ordnance Survey's free trial ran out at 4:48am. The first anyone knew was people joining
who got no list of addresses. Ordnance Survey doesn't say what's left, but Ideal Postcodes does, to
whoever holds the account's management key. So every hour we ask it, and it's a job for Adnan (only he
can pay) when what's left wouldn't cover three days like the busiest of the last week. It comes off
by itself once there's more.
"""
import logging

import httpx
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.services import jobs

log = logging.getLogger(__name__)

KEYS = "https://api.ideal-postcodes.co.uk/v1/keys"
DAYS = 3  # enough to hear about it, buy more and still have a day in hand
AT_LEAST = 100  # after a quiet week, one email push can use this in an afternoon


def _ask(what: str, **params) -> dict:
    s = get_settings()
    r = httpx.get(f"{KEYS}/{s.ideal_postcodes_api_key}/{what}", params=params, timeout=10,
                  headers={"Authorization": f"Bearer {s.ideal_postcodes_management_key}"})
    r.raise_for_status()
    return r.json()["result"]


def check(db: Session, now=None) -> dict:
    """The worker, every hour. Off without both keys."""
    s = get_settings()
    if not s.ideal_postcodes_api_key or not s.ideal_postcodes_management_key:
        return {}
    end = int((now or jobs._now()).timestamp() * 1000)
    try:
        left = int(_ask("details")["lookups_remaining"])
        used = [int(d["count"]) for d in _ask("usage", start=end - 7 * 86_400_000, end=end)["dailyCount"]]
    except httpx.HTTPStatusError as e:
        # Never the error itself: it quotes the address we asked, and our key is in it
        code = e.response.status_code
        log.warning("address credit: Ideal Postcodes answered %s", code)
        if code in (401, 403, 404):  # it won't mend by itself, and a warning that can't come is worse than none
            jobs.sync(db, "credit", {"credit:unseen": {
                "title": "Can't see how many address searches are left", "needs": "adnan",
                "lines": [("Ideal Postcodes refuses our management key "
                          f"({code}), so there'd be no warning before they run out. "
                          "The key is on its account page, and goes in the server's settings.")]}})
        return {"refused": code}
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        log.warning("address credit: couldn't ask Ideal Postcodes (%s)", type(e).__name__)
        return {}  # what we said last time stands until we can ask again
    busiest = max(used, default=0)
    low = left < max(AT_LEAST, DAYS * busiest)
    jobs.sync(db, "credit", {"credit:ideal": {
        "title": "Paid address searches are running out", "needs": "adnan", "lines": [
            (f"{_about(left)} left at Ideal Postcodes, and the busiest day this week used {busiest}. When "
             "they're gone, people joining may get no list of addresses. Buy more: "
             "<https://ideal-postcodes.co.uk/pricing|ideal-postcodes.co.uk>.")]}} if low else {})
    return {"left": left, "busiest": busiest}


def _about(n: int) -> str:
    """In fifties, so the board isn't edited for every search. Never more than there are."""
    return "None" if n <= 0 else "Fewer than 50" if n < 50 else f"About {n // 50 * 50}"
