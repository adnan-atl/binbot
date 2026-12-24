"""
Streets' bin days, saved while their council is answering, for when it isn't.

On 22 Dec 2026 a supplier went offline and took 43 councils' checkers with it, and everybody who joined
there got no bin days. So in the places Binjamin wants to grow (AREAS), each night we ask the council about
one home in every postcode and keep what it says. When somebody joins there and the council isn't answering,
they're shown their street's days to say yes to (own_days.saved_for), and nothing is booked until they do.

  collect()  after midnight, only while nobody is using Binjamin, and gently: one question at a time for each
             council, ten seconds apart, at most A_NIGHT of them. SAVE_AHEAD=false stops it.
  rule()     the day, how often and which week. None until only one answer fits everything the council said:
             a council that gives one date at a time has to be asked about three times first.

Never a guess, never a street's calendar (it's kept in a table of its own), never a paid address search:
the postcodes come from a free list (ons_addresses.py), and two councils list a postcode's homes themselves.
"""
import logging
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters import overrides
from app.adapters.base import AdapterError, RawCollection
from app.adapters.manual import expand_rule
from app.core.config import get_settings
from app.core.db import session_factory
from app.models import Property, SavedRound
from app.services import council_maps, lookup_check, ons_addresses
from app.services.normalize import categorise

log = logging.getLogger(__name__)

A_NIGHT = 400  # questions to one council
APART = 10  # seconds, at least, between two questions to the same council
LONGEST = timedelta(hours=2)
GIVE_UP = 3  # failures running: the council is having a bad night
HOMES_KEPT, HOMES_A_NIGHT = 6, 3  # some of a postcode's addresses are shops, plots or gone
SMALLEST = 5  # addresses. Smaller postcodes are mostly a business or a farm

# Ten days apart, not fourteen: asked every other week, a weekly bin looks just like a fortnightly one
AGAIN = timedelta(days=10)
KNOWN = timedelta(weeks=8)  # once we know its days, only to see that they haven't changed
TOO_OLD = timedelta(weeks=17)
VISITS_KEPT = 6

# When a usual day may not be the day, so nothing is worked out from these dates. England's bank holidays and
# the days after, until the late one in August 2027.
CHRISTMAS = (date(2026, 12, 24), date(2027, 1, 9))
BREAKS = [CHRISTMAS, (date(2027, 3, 26), date(2027, 4, 3)), (date(2027, 5, 3), date(2027, 5, 8)),
          (date(2027, 5, 31), date(2027, 6, 5)), (date(2027, 8, 30), date(2027, 9, 4))]
OFTEN = {"weekly": 1, "fortnightly": 2, "three_weekly": 3, "four_weekly": 4}
KINDS = {"general", "recycling", "food", "glass", "paper"}  # not garden: a paid extra, so one home says nothing
WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


# ---- each council's own list of a postcode's homes, for the two that go by name -------------------

WAVERLEY = "https://wav-wrp.whitespacews.com/"


def waverley_homes(postcode: str, client: httpx.Client | None = None) -> list[str]:
    with client or httpx.Client(headers={"User-Agent": overrides.UA}, timeout=30, follow_redirects=True) as http:
        r = http.get(WAVERLEY)
        r.raise_for_status()
        track = re.search(r"Track=[^&\"']+", r.text)
        if track is None:
            raise AdapterError("waverley: the form has changed")
        r = http.post(f"{WAVERLEY}mop.php?serviceID=A&{track.group(0)}&seq=2", data={
            "address_name_number": "", "address_street": "", "street_town": "", "address_postcode": postcode})
        r.raise_for_status()
    links = BeautifulSoup(r.text, "html.parser").find_all("a", class_="app-subnav__link")
    return [a["aria-label"] for a in links if "," in (a.get("aria-label") or "")]


def cotswold_homes(postcode: str) -> list[str]:
    with httpx.Client(headers={"User-Agent": overrides.UA}, timeout=30, follow_redirects=True,
                      verify=overrides._cotswold_tls()) as http:
        found = overrides._aura(http, overrides._cotswold_context(http), "aura://LookupController/ACTION$lookup", {
            "objectApiName": "Case", "fieldApiName": "Property__c", "pageParam": 1, "pageSize": 50, "q": postcode,
            "searchType": "TypeAhead", "targetApiName": "Property__c",
            "body": {"sourceRecord": {"apiName": "Case", "fields": {"Id": None}}}})
    return [r["fields"]["Name"]["value"] for part in (found.get("lookupResults") or {}).values()
            for r in part.get("records") or []]


# ---- where --------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Area:
    name: str
    region: str  # its part of the ONS directory
    only: tuple[str, ...] = ()  # the first half of a postcode, when it isn't the whole council
    homes: Callable[[str], list[str]] | None = None  # None: it takes an address's reference number
    start: date = date.min  # a council that only says the next few weeks has no usual ones to give before then


AFTER_CHRISTMAS = CHRISTMAS[1] + timedelta(days=1)
AREAS = {
    "E07000207": Area("Elmbridge", "SE", start=AFTER_CHRISTMAS),
    "E07000216": Area("Waverley", "SE", homes=waverley_homes, start=AFTER_CHRISTMAS),
    "E07000210": Area("Mole Valley", "SE", start=AFTER_CHRISTMAS),
    "E07000240": Area("St Albans", "EE", start=AFTER_CHRISTMAS),
    "E07000079": Area("Cotswold", "SW", homes=cotswold_homes, start=AFTER_CHRISTMAS),
    "E06000054": Area("Wiltshire", "SW", only=("SN16", "SN8")),  # Malmesbury and Marlborough
}


# ---- what the council's answers add up to --------------------------------------------------------

def _pieces(asked: date, dates: list[date]) -> list[tuple[date, list[date]]]:
    """One answer cut where a holiday interrupts it: [(from this day, these were all its dates)]."""
    out, start = [], asked
    for first, last in BREAKS:
        out.append((start, [d for d in dates if start <= d < first]))
        start = max(start, last + timedelta(days=1))
    out.append((start, [d for d in dates if d >= start]))
    return [(s, ds) for s, ds in out if ds]


def _fits(r: dict, start: date, dates: list[date]) -> bool:
    """Exactly these dates and no others before the last. On the day itself some councils already say the
    next one, so a collection on the day we asked may be missing."""
    got = expand_rule(r, start, (dates[-1] - start).days)
    return got == dates or got[:1] == [start] and got[1:] == dates


def rule(visits: list[tuple[date, list[date]]]) -> dict | None:
    """The one pattern that gives back what the council said every time it was asked. None when two still
    could. When none does, its rounds may have changed: then the same from its later answers alone."""
    pieces = [p for asked, dates in visits for p in _pieces(asked, sorted(set(dates)))]
    said = {d for _, ds in pieces for d in ds}
    if len(said) < 2:
        return None
    fits = []
    for often in OFTEN if len({d.weekday() for d in said}) == 1 else ():
        r = {"days": [WEEKDAYS[min(said).weekday()]], "frequency": often, "anchor": max(said).isoformat(), "moves": {}}
        if all(_fits(r, start, ds) for start, ds in pieces):
            fits.append(r)
    if not fits:
        return rule(visits[1:])
    return fits[0] if len(fits) == 1 else None


def _same_round(a: dict, b: dict) -> bool:
    apart = (date.fromisoformat(a["anchor"]) - date.fromisoformat(b["anchor"])).days
    return a["frequency"] == b["frequency"] and apart % (7 * OFTEN[a["frequency"]]) == 0


def rules(row: SavedRound) -> dict[str, dict]:
    """{kind of bin: its rule}, for a whole street or not at all: a bin left out would look
    like one that doesn't go out."""
    if not row.visits:
        return {}
    out: dict[str, dict] = {}
    for label in row.visits[-1]["bins"]:
        kind = categorise(label, row.gss_code).value
        if kind not in KINDS:
            continue
        found = rule([(date.fromisoformat(v["asked"]), [date.fromisoformat(d) for d in v["bins"][label]])
                      for v in row.visits if label in v["bins"]])
        if found is None or kind in out and not _same_round(out[kind], found):
            return {}
        out[kind] = found
    return out if "general" in out else {}


def for_home(db: Session, prop: Property, today: date) -> tuple[SavedRound, dict[str, dict]] | None:
    row = db.scalar(select(SavedRound).where(
        SavedRound.gss_code == prop.council.gss_code, SavedRound.postcode == prop.postcode)) if prop.council else None
    if row is None or not row.visits or today - date.fromisoformat(row.visits[-1]["asked"]) > TOO_OLD:
        return None
    found = rules(row)
    return (row, found) if found else None


# ---- asking -------------------------------------------------------------------------------------

def _spread(homes: list[str], n: int = HOMES_KEPT) -> list[str]:
    """A few from along the whole list, the middle first."""
    homes = list(dict.fromkeys(homes))
    if len(homes) <= n:
        return homes
    picked = [homes[(2 * i + 1) * len(homes) // (2 * n)] for i in range(n)]
    return sorted(picked, key=lambda h: abs(picked.index(h) - n // 2))


def _by_number(uprns: list[str]) -> list[str]:
    """Twelve figures first: councils numbered their homes that way, and later plots and masts often aren't."""
    long = sorted(u for u in uprns if len(u) == 12)
    return _spread(long if len(long) >= SMALLEST else sorted(uprns, key=int))


def fill(db: Session, now: datetime, read=ons_addresses.read) -> int:
    """The postcodes of every area that has none yet, due tonight. A few minutes, once."""
    have = set(db.scalars(select(SavedRound.gss_code).distinct()))
    db.commit()
    wanted = {g: a for g, a in AREAS.items() if g not in have}
    new = 0
    for region in sorted({a.region for a in wanted.values()}):
        here = {g for g, a in wanted.items() if a.region == region}
        for (gss, postcode), uprns in read(region, here).items():
            area = AREAS[gss]
            if len(uprns) < SMALLEST or area.only and postcode.split(" ")[0] not in area.only:
                continue
            db.add(SavedRound(gss_code=gss, postcode=postcode, homes=[] if area.homes else _by_number(uprns), due_at=now))
            new += 1
        db.commit()
    return new


def _home(area: Area, row: SavedRound, home: str) -> SimpleNamespace:
    by_name = area.homes is not None
    return SimpleNamespace(postcode=row.postcode, uprn=None if by_name else home, parent_uprn=None,
                           house_number=home.split(",")[0].strip() if by_name else None,
                           # Never empty: a scraper that wants the street would pay to search for it
                           address_line=home if by_name else row.postcode)


# How a scraper that didn't tell us in our own words says that an address has no bins (Mole Valley's)
_NOTHING_THERE = re.compile(r"no (collection|bin)s?( data)? (were |was )?found", re.IGNORECASE)


def _shares_bins(items: list[RawCollection]) -> bool:
    return any("communal" in i.label.lower() for i in items)


def ask(row: SavedRound, today: date) -> tuple[int, Exception | None]:
    """One postcode: up to three of its homes, until one has bins. How many times the council was asked,
    and what went wrong when that's the council's trouble and not the address's."""
    from app.services.schedule import fetch_collections

    area, asked = AREAS[row.gss_code], 0
    council = SimpleNamespace(gss_code=row.gss_code, name=area.name, adapter="ask")
    try:
        if not row.homes and area.homes:
            asked += 1
            row.homes = _spread([h for h in area.homes(row.postcode) if not council_maps._SHARED.search(h)])
        for home in list(row.homes[:HOMES_A_NIGHT]):
            asked += 1
            try:
                items = fetch_collections(council, _home(area, row, home))
            except AdapterError as e:
                if not (lookup_check.about_the_address(e) or _NOTHING_THERE.search(str(e))):
                    raise
                items = []
            if items and not _shares_bins(items):
                bins: dict[str, list[str]] = {}
                for i in items:  # the usual day, where we know the council's page moves it
                    bins.setdefault(i.label, []).append((i.usual or i.date).isoformat())
                row.visits = [*row.visits, {"asked": today.isoformat(), "bins": {k: sorted(set(v)) for k, v in bins.items()}}
                              ][-VISITS_KEPT:]
                row.misses = 0
                return asked, None
            row.homes = [*(h for h in row.homes if h != home), home]  # to the back: the others first next time
    except (AdapterError, httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        return asked, e
    row.misses += 1
    return asked, None


def _ask_council(gss: str, until: float, now: datetime) -> dict:
    """Tonight's questions to one council."""
    out = {"asked": 0, "answered": 0, "failed": 0}
    running = 0
    db = session_factory()()
    try:
        while out["asked"] < A_NIGHT and running < GIVE_UP:
            row = db.scalar(select(SavedRound).where(SavedRound.gss_code == gss, SavedRound.due_at <= now)
                            .order_by(SavedRound.due_at, SavedRound.postcode).limit(1))
            if row is None:
                break
            db.expunge(row)
            db.commit()  # nothing held open while the council takes its time
            if not lookup_check.wait_for_quiet(db, until):
                break
            started = time.monotonic()
            asked, wrong = ask(row, now.date())
            out["asked"] += asked
            if wrong is not None:
                log.info("%s didn't answer: %s", AREAS[gss].name, type(wrong).__name__)
                out["failed"] += 1
                running += 1
                row.due_at = now + timedelta(hours=20)  # so that one bad postcode is never first every night
            else:
                running = 0
                out["answered"] += not row.misses
                row.ready = bool(rules(row))
                row.due_at = now + (KNOWN if row.ready or row.misses >= HOMES_KEPT // HOMES_A_NIGHT else AGAIN)
            db.merge(row)
            db.commit()
            time.sleep(max(0.0, APART * max(asked, 1) - (time.monotonic() - started)))
    finally:
        db.close()
    return out


def collect(db: Session, now: datetime | None = None) -> dict:
    """Every night. Councils side by side, each asked one question at a time."""
    if not get_settings().save_ahead:
        return {}
    now = now or datetime.now(UTC)
    try:
        new = fill(db, now)
    except (httpx.HTTPError, OSError, StopIteration, ValueError) as e:  # tomorrow, then
        log.warning("couldn't read the ONS list of addresses: %s", type(e).__name__)
        db.rollback()
        new = 0
    until = time.monotonic() + LONGEST.total_seconds()
    tonight = [g for g, a in AREAS.items() if a.start <= now.date()]
    with ThreadPoolExecutor(max_workers=max(1, len(tonight))) as pool:
        said = dict(zip(tonight, pool.map(lambda g: _ask_council(g, until, now), tonight)))
    return {"new": new, **{AREAS[g].name: s for g, s in said.items()}}


def look(db: Session) -> list[str]:
    """How far it's got, a line an area, for ops."""
    count = dict(db.execute(select(SavedRound.gss_code, func.count()).group_by(SavedRound.gss_code)).all())
    ready = dict(db.execute(select(SavedRound.gss_code, func.count()).where(SavedRound.ready)
                            .group_by(SavedRound.gss_code)).all())
    return [f"{a.name}: days we could show somebody for {ready.get(g, 0)} of {count.get(g, 0)} postcodes"
            for g, a in AREAS.items()]
