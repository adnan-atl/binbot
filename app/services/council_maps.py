"""
A council's own map, for when its bin checker is down.

On 22 Dec 2026 the company that runs 32 councils' checkers went offline for days, and people joining in
those places got no bin days. Hounslow also has an address map, run by somebody else. It gives each home's
collection day and zone, and the council's calendar for the zone gives the weeks.

A map knows less than the checker: homes that share big bins can have other days (one
estate in Hounslow has rubbish every Friday, and the map says every other Wednesday). So what it says is only ever put to
the resident as a question, kept as their own days (own_days.STAND_IN), and the council's calendar takes
over once it's back (own_days.adopt). It never touches a street's calendar.
"""
import html
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

import httpx

from app.adapters.overrides import UA
from app.models import Property

log = logging.getLogger(__name__)

TIMEOUT = 6  # somebody is waiting
_DAYS = {"Monday": "MON", "Tuesday": "TUE", "Wednesday": "WED", "Thursday": "THU", "Friday": "FRI"}
# Flats mostly share bins, and those go out on days the map doesn't have
_SHARED = re.compile(r"\b(flats?|apartments?|apt|studios?|maisonette|penthouse)\b", re.IGNORECASE)


@dataclass(frozen=True)
class MapBin:
    category: str
    rule: dict  # as own_days keeps it: days, frequency, anchor, moves


# ---- Hounslow ------------------------------------------------------------------------------------
# The address search on hounslow.gov.uk/collections/recycling-rubbish-collection-days
HOUNSLOW = "https://hounslow.statmap.co.uk/map/Cluster.svc"
HOUNSLOW_SCRIPT = r"\Aurora\Cluster_Demo\Cluster_waste_and_recycling.AuroraScript$"
# "Rubbish collection calendar", zones A and B, November 2026 to April 2027 (files 14618 and 14617, read
# 23 Dec 2026): the Monday of a week the black bin goes out in. The other weeks are garden waste.
HOUNSLOW_WEEKS = {"A": date(2026, 11, 2), "B": date(2026, 11, 9)}
HOUNSLOW_UNTIL = date(2027, 4, 30)
# Christmas is in app/data/christmas. The calendar's two other bank holidays, both a day later:
HOUNSLOW_EASTER = {"2027-03-26": "2027-03-27", "2027-03-29": "2027-03-30"}


def hounslow_home(text: str, uprn: str) -> dict | None:
    """This home in the map's answer to a postcode: it matches loosely, so other streets are in there too."""
    found = json.loads(re.sub(r"^\w+\(|\);?\s*$", "", text.strip())).get("Locations") or []
    return next((h for h in found if h["Description"].strip().endswith(f"@ {uprn}")), None)


def hounslow_day(text: str) -> tuple[str, str] | None:
    """("WED", "B") from the page about one home. None when either is missing: some homes have neither."""
    m = re.search(r'getElementById\("DR1"\)\.innerHTML="(.*)";', text)
    words = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", json.loads(f'"{m.group(1)}"'))).split()) if m else ""
    got = re.search(r"collection day is: (\w+) Your collection zone is: ([AB])\b", words)
    return (_DAYS[got.group(1)], got.group(2)) if got and got.group(1) in _DAYS else None


def hounslow(prop: Property, today: date, client: httpx.Client) -> list[MapBin]:
    if today > HOUNSLOW_UNTIL - timedelta(days=28):
        return []  # the next calendar has to be read first
    r = client.get(f"{HOUNSLOW}/findLocation",
                   params={"callback": "cb", "script": HOUNSLOW_SCRIPT, "address": prop.postcode})
    r.raise_for_status()
    home = hounslow_home(r.text, prop.uprn.lstrip("0"))
    if home is None:
        return []
    r = client.get(f"{HOUNSLOW}/getpage", params={
        "script": HOUNSLOW_SCRIPT, "taskId": "Cluster_Demo", "format": "js", "updateOnly": "true",
        "query": f"x={home['X']};y={home['Y']};id={home['Id']}"})
    r.raise_for_status()
    got = hounslow_day(r.text)
    if got is None:
        return []
    day, zone = got
    first = HOUNSLOW_WEEKS[zone] + timedelta(days=list(_DAYS.values()).index(day))

    def every(often: str) -> dict:
        return {"days": [day], "frequency": often, "anchor": first.isoformat(), "moves": dict(HOUNSLOW_EASTER)}

    return [MapBin("general", every("fortnightly")), MapBin("recycling", every("weekly")),
            MapBin("food", every("weekly"))]


# Garden waste is left out everywhere: it's a paid extra, and a map can't say who pays
MAPS: dict[str, Callable[[Property, date, httpx.Client], list[MapBin]]] = {"E09000018": hounslow}


def look(prop: Property | None, today: date, client: httpx.Client | None = None) -> list[MapBin]:
    """The bins its council's map gives a home. Empty when there's no map, it doesn't know this home, or
    it isn't answering either."""
    ask = MAPS.get(prop.council.gss_code) if prop is not None and prop.council else None
    if ask is None or not prop.uprn or prop.parent_uprn or _SHARED.search(prop.address_line or ""):
        return []
    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=TIMEOUT)
    try:
        return ask(prop, today, http)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        log.warning("%s's map: %s", prop.council.name, type(e).__name__)
        return []
    finally:
        if client is None:
            http.close()
