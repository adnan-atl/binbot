"""
A council's own map, for when its bin checker is down.

On 22 Dec 2026 the company that runs 32 councils' checkers went offline for days, and people joining in
those places got no bin days. Hounslow also has an address map, run by somebody else. It gives each home's
collection day and zone, and the council's calendar for the zone gives the weeks.

Dudley's "In my area" page and Tendring's recycling map are the same kind of thing.

A map knows less than the checker: homes that share big bins can have other days (one estate in Hounslow
has rubbish every Friday, and the map says every other Wednesday). So what it says is only ever put to the
resident as a question, kept as their own days (own_days.STAND_IN), and the council's calendar takes over
once it's back (own_days.adopt). It never touches a street's calendar.
"""
import html
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import pairwise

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


# ---- Dudley --------------------------------------------------------------------------------------
# "In my area": the next dates for this very home, before Christmas moves them (app/data/christmas has that)
DUDLEY = "https://maps.dudley.gov.uk/getdata.aspx"
_DUDLEY_BINS = {"residual": "general", "recycling": "recycling", "garden": "garden"}


def _coming(text: str, today: date) -> list[date]:
    """"25 Dec, 8 Jan" as dates: the page leaves the year out."""
    out = []
    for d in text.split(","):
        when = datetime.strptime(f"{d.strip()} {today.year}", "%d %b %Y").date()
        out.append(when if when >= today - timedelta(days=60) else when.replace(year=today.year + 1))
    return out


def dudley(prop: Property, today: date, client: httpx.Client) -> list[MapBin]:
    r = client.get(DUDLEY, params={"RequestType": "LocalInfo", "ms": "mapsources/MyHouse", "format": "JSON",
                                   "group": "Domestic Waste Collection", "uid": prop.uprn.lstrip("0")})
    r.raise_for_status()
    said = (r.json().get("Results") or {}).get("Waste_Collection") or {}
    said = {re.sub("_+", " ", k).lower(): v for k, v in said.items()}  # "Next___residual___waste___collections"
    bins = []
    for kind, category in _DUDLEY_BINS.items():
        weekday = said.get(f"{kind} waste every other")
        if weekday not in _DAYS:
            continue  # garden waste says "No collection" for a home that doesn't pay for it
        dates = _coming(said.get(f"next {kind} waste collections") or said[f"next {kind} collections"], today)
        if any(d.strftime("%A") != weekday for d in dates) or any((b - a).days != 14 for a, b in pairwise(dates)):
            return []  # not what we read
        bins.append(MapBin(category, {"days": [_DAYS[weekday]], "frequency": "fortnightly",
                                      "anchor": dates[0].isoformat(), "moves": {}}))
    if not any(b.category == "general" for b in bins):
        return []
    food = said.get("food waste every")
    if food in _DAYS:
        bins.append(MapBin("food", {"days": [_DAYS[food]], "frequency": "weekly",
                                    "anchor": _on(today, food).isoformat(), "moves": {}}))
    return bins


def _on(monday_or_later: date, weekday: str) -> date:
    """The first such weekday from that date on."""
    return monday_or_later + timedelta(days=(list(_DAYS).index(weekday) - monday_or_later.weekday()) % 7)


# ---- Tendring ------------------------------------------------------------------------------------
# The map behind tendringdc.gov.uk/content/recycling-changes: the rounds from 5 October 2026
TENDRING = ("https://services1.arcgis.com/XGj3Xy4TNq2ZdezO/arcgis/rest/services/"
            "NEW_Waste_Round_Changes_Oct26/FeatureServer/0/query")
# "Your collection calendar" A and B, October 2026 to March 2027 (read 23 Dec 2026): the Monday of a green
# week, when the wheelie bin and the green box go out. The red box goes in the other weeks, food in all.
TENDRING_WEEKS = {"A": date(2026, 12, 7), "B": date(2026, 12, 14)}
TENDRING_UNTIL = date(2027, 3, 31)


def tendring(prop: Property, today: date, client: httpx.Client) -> list[MapBin]:
    if today > TENDRING_UNTIL - timedelta(days=28):
        return []  # the next calendar has to be read first
    if not re.fullmatch(r"[A-Z0-9 ]+", prop.postcode):
        return []
    r = client.get(TENDRING, params={
        "where": f"FullAddress LIKE '%, {prop.postcode}'", "returnGeometry": "false", "f": "json",
        "outFields": "UPRN,NEWRefuseDay,NEWRefuseWeek,NEWDMRDay,NEWDMRWeek"})
    r.raise_for_status()
    homes = [f["attributes"] for f in r.json()["features"]]
    # Its long UPRNs have been rounded to 100000000000, so a home it can't name needs a street that agrees
    mine = [h for h in homes if str(h["UPRN"]) == prop.uprn.lstrip("0")] or homes
    rounds = {(h["NEWRefuseDay"], h["NEWRefuseWeek"], h["NEWDMRDay"], h["NEWDMRWeek"]) for h in mine}
    if len(rounds) != 1:
        return []
    day, week, box_day, box_week = rounds.pop()
    if day not in _DAYS or box_day not in _DAYS or box_week not in TENDRING_WEEKS \
            or week != "Weekly" and (day, week) != (box_day, box_week):
        return []  # a few homes have a mixture the calendar doesn't

    def every(often: str, on: str) -> dict:
        return {"days": [_DAYS[on]], "frequency": often, "moves": {},
                "anchor": _on(TENDRING_WEEKS[box_week], on).isoformat()}

    return [MapBin("general", every("weekly" if week == "Weekly" else "fortnightly", day)),
            MapBin("recycling", every("weekly", box_day)), MapBin("food", every("weekly", box_day))]


# Garden waste is left out unless the map says this home pays for it, as Dudley's does
MAPS: dict[str, Callable[[Property, date, httpx.Client], list[MapBin]]] = {
    "E09000018": hounslow, "E08000027": dudley, "E07000076": tendring}


def look(prop: Property | None, today: date, client: httpx.Client | None = None) -> list[MapBin]:
    """The bins its council's map gives a home. Empty when there's no map, it doesn't know this home, or
    it isn't answering either."""
    ask = MAPS.get(prop.council.gss_code) if prop is not None and prop.council else None
    if ask is None or not prop.uprn or prop.parent_uprn or _SHARED.search(prop.address_line or ""):
        return []
    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=TIMEOUT, follow_redirects=True)
    try:
        return ask(prop, today, http)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        log.warning("%s's map: %s", prop.council.name, type(e).__name__)
        return []
    finally:
        if client is None:
            http.close()
