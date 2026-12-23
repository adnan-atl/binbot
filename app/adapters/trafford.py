"""
Trafford: the council's page gives a home's day and which of ten printed calendars it's on ("FRI-A").
Nobody had built a lookup for it. One plain request, well under a second.

All ten are one four-week pattern, read off the calendars for November 2026 to November 2027 on 23 Dec
2026. When the council puts the next year's up this says so and stops, so somebody reads the new ones.
What moves at Christmas is on its page in app/data/christmas ("lookup": true).
"""
import json
import re
from datetime import date, timedelta

import httpx

from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

PAGE = "https://apps.trafford.gov.uk/bincollections/"
YEAR = "2026-27"
STARTS, ENDS = date(2026, 11, 2), date(2027, 11, 30)  # the Monday of the first week, and the last day printed
GREY, BLUE, BLACK = "Grey bin (general waste)", "Blue bin (paper and card)", "Black bin (mixed recycling)"
GREEN = "Green bin or caddy (food waste)"  # every week, with whichever other bin it is
WEEKS = {"A": (BLUE, GREY, BLACK, GREY), "B": (GREY, BLACK, GREY, BLUE)}
DAYS = ("MON", "TUE", "WED", "THU", "FRI")
_CALENDAR = re.compile(r"(\d{4}-\d{2}).*?\b(MON|TUE|WED|THU|FRI)\w*[-_ ]([AB])\b", re.I)
_DATA = "collectionData = JSON.parse("  # how the page hands its homes to its own script, calendars and all


def homes(html: str) -> list[dict]:
    at = html.find(_DATA) + len(_DATA)
    try:
        if at < len(_DATA):
            raise ValueError
        return [] if html.startswith("'[]'", at) else json.loads(json.JSONDecoder().raw_decode(html, at)[0])
    except ValueError as e:
        raise AdapterError("trafford.gov.uk: the page has changed", retryable=False) from e


def pick(rows: list[dict], uprn: str | None, house: str | None) -> dict | None:
    """The home by its UPRN, or failing that the one address starting with its number ("11" isn't "11A")."""
    refs = {str(r["Id"]).lstrip("0"): r for r in rows}
    if uprn and uprn.lstrip("0") in refs:
        return refs[uprn.lstrip("0")]
    starts = re.compile(rf"{re.escape((house or '').strip())}(?![\w/-])", re.I) if (house or "").strip() else None
    found = [r for r in rows if starts and starts.match(r["Address"])]
    return found[0] if len(found) == 1 else None


def collections(day: str, side: str) -> list[RawCollection]:
    first, out = STARTS + timedelta(days=DAYS.index(day)), []
    for week in range(60):
        d = first + timedelta(weeks=week)
        if d <= ENDS:
            out += [RawCollection(WEEKS[side][week % 4], d), RawCollection(GREEN, d)]
    return out


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None) -> list[RawCollection]:
    from app.adapters.overrides import UA

    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=20, follow_redirects=True)
    try:
        r = http.post(PAGE, data={"Postcode": lookup.postcode})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise AdapterError(f"trafford.gov.uk: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    home = pick(homes(r.text), lookup.uprn, lookup.house_number)
    if home is None:
        raise AdapterError("address not in Trafford's list for this postcode", retryable=False)
    told = [c for c in home.get("Collections") or [] if c.get("CalendarLink")]
    if not told:
        raise NoCollectionsForAddress("trafford.gov.uk: no calendar for this address")
    name = told[0]["CalendarLink"].rsplit("/", 1)[-1].replace("%20", " ")
    said = _CALENDAR.search(name)
    if len(told) > 1 or not said or said[1] != YEAR or not str(told[0].get("CollectionDay")).upper().startswith(said[2].upper()):
        raise AdapterError(f"trafford.gov.uk: a calendar we haven't read: {name[:60]}", retryable=False)
    return collections(said[2].upper(), said[3].upper())
