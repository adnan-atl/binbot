"""
What each council's own Christmas page says moves: one entry a council in app/data/christmas (its
README says how to write one). Used three ways:
  - calendars residents enter by hand: stored into the rule's "moves" when it's saved, so the form
    shows them filled in and the resident can still change any of them
  - lookups that leave the changes out: the page is applied to what they say (left_out)
  - checking that a council's calendar agrees with its page before a list goes out (xmas_check.py)

A page can also be read while Binjamin is running (jobs.read_pages). Those are only ever used for the
check, never to change a date, until they're in the folder.
"""
import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from app.adapters.base import RawCollection
from app.adapters.manual import MAX_MOVE_DAYS
from app.services.normalize import categorise, colour_of, council_colour

FOLDER = Path(__file__).resolve().parent.parent / "data" / "christmas"
SEASON = "2026-12-14"  # nothing before this matters to a bin typed in now
LEFT_OPEN = "unknown"  # the page says this day moves, but not to when (or not for which homes)
CLOSED = ("2026-12-25", "2027-01-01")
CHANGES = (date(2026, 12, 21), date(2027, 1, 9))  # the usual days a council may collect on another one


@lru_cache(maxsize=1)
def _table() -> dict[str, dict]:
    """{council code: what its page says}."""
    return {entry["code"]: entry for path in sorted(FOLDER.glob("[a-z].json"))
            for entry in json.loads(path.read_text(encoding="utf-8"))}


@lru_cache(maxsize=1)
def timetables() -> dict[str, dict]:
    """The handful of tables most councils use, by name ("a_day_later")."""
    return json.loads((FOLDER / "_timetables.json").read_text(encoding="utf-8"))


def _moves(entry: dict, category: str, often: bool = False) -> dict[str, str | None]:
    """{usual day: new day, None for no collection, or "unknown"} for one kind of bin, with the
    entry's timetable, pause and skipped days written out. often: for a home where it goes out more
    than once a week, which some councils treat differently (Westminster: no extra day)."""
    cat = entry.get("categories", {}).get(category, {})
    moves = dict(cat["moves"]) if "moves" in cat else {**timetables().get(entry.get("timetable"), {}),
                                                       **entry.get("moves", {})}
    if often:
        moves.update(cat.get("often", {}))
    moves.update({d: None for d in cat.get("skip", [])})
    if cat.get("paused"):
        d, last = map(date.fromisoformat, cat["paused"])
        while d <= last:
            moves[d.isoformat()] = None
            d += timedelta(days=1)
    return moves


def goes_often(dates) -> bool:
    """More than once a week. A day that moved makes one short gap, or two: not three."""
    ds = sorted(dates)
    return sum((b - a).days < 6 for a, b in zip(ds, ds[1:])) > 2


def has_table(gss: str | None) -> bool:
    """Its page has been read and gives the new days, the same ones for the whole council."""
    entry = _table().get(gss or "") or {}
    return bool(entry) and not entry.get("areas") and any(k in entry for k in ("timetable", "moves"))


def council_moves(gss: str | None, category: str, often: bool = False) -> dict:
    """{usual date: new date, or None for no collection} for this council and kind of bin. often: it
    goes out more than once a week."""
    entry = _table().get(gss or "")
    if not entry or entry.get("areas"):  # which area a home is in, only its own calendar knows
        return {}
    out = {}
    for d, to in _moves(entry, category, often).items():
        if d < SEASON or to == LEFT_OPEN and d not in CLOSED:
            continue
        if to == LEFT_OPEN:  # nobody comes that day, and we can't say when they will
            out[d] = None
            continue
        # Weeks later is this one missed and the next one as usual (York's recycling, 25 Dec to 8 Jan)
        weeks = to and abs((date.fromisoformat(to) - date.fromisoformat(d)).days) > MAX_MOVE_DAYS
        out[d] = None if weeks else to
    return out


def says_when(gss: str | None, label: str, category: str, usual: date) -> bool:
    """Do we know what happens to a bin due on this day? Over Christmas only a page that gives the new
    days can say. South Gloucestershire's tells people to check their calendar, so a Thursday round
    carried on there was down for Thu 31 Dec while its black bin was on Sat 2 Jan (23 Dec 2026)."""
    found = pages(gss)
    if len(found) == 1 and has_table(gss):
        kind = found[0].kind(label, category)
        said = found[0].moves(kind)
        if said is not None:  # two readings: garden waste the week it's back, moved like the rest or not
            return usual not in found[0].left_open(kind) and len({m.get(usual, usual) for m in said}) == 1
    return not CHANGES[0] <= usual <= CHANGES[1]


# ---- the page, for checking a calendar against -------------------------------------------------

_NEW_CODES = {"E08000038": "E08000016", "E08000039": "E08000019"}  # Barnsley, Sheffield: council_colours.json has the old ones
_JUST_A_COLOUR = re.compile(r"\w+ (lidded |wheelie |wheeled )?(bin|box|bag|caddy|sack|lid)s?")


@dataclass(frozen=True)
class Page:
    """One timetable from a council's Christmas page."""
    entry: dict
    gss: str = ""

    @property
    def official(self) -> bool:
        """The council's own page, not somebody's copy of it."""
        return not self.entry.get("secondary")

    @property
    def calendar(self) -> bool:
        """The page has no table: it says the council's own calendar already has the changes."""
        return bool(self.entry.get("calendar"))

    @property
    def as_usual(self) -> set[date]:
        """Bank holidays the page says bins are collected on as normal."""
        return {date.fromisoformat(d) for d in self.entry.get("as_usual", [])}

    def kind(self, label: str, category: str) -> str:
        """What the page would call this bin. "Brown bin" is garden waste to most councils and
        glass and cans in Barnsley: the entry says ("bins"), then the council's own colours."""
        colour = colour_of(label.lower())
        said, told = label.strip().lower(), self.entry.get("bins", {}).get(colour)
        if told and said == colour:  # only "Green": the entry has to say, a colour alone can be anything
            return told
        if not colour or not _JUST_A_COLOUR.fullmatch(said):
            return category
        if told:
            return told
        kinds = [k for k in ("recycling", "general", "food", "garden")
                 if council_colour(_NEW_CODES.get(self.gss, self.gss), k) == colour]
        return kinds[0] if len(kinds) == 1 else category

    def moves(self, category: str, often: bool = False) -> list[dict[date, date | None]] | None:
        """{usual day: the day it goes out instead, or None for not at all} for one kind of bin.
        Two when the page can be read two ways (garden waste after a pause: moved like the rest, or
        back to normal). None when it doesn't say: garden waste has its own rules nearly everywhere,
        so an entry has to mention it ("garden": {} when it moves with the rest)."""
        cats = self.entry.get("categories", {})
        if category == "garden" and "garden" not in cats:
            return None
        both = [_moves(self.entry, category, often)]
        cat = cats.get(category, {})
        if "paused" in cat and "moves" not in cat:
            both.append(_moves({"categories": {category: cat}}, category, often))
        return [{date.fromisoformat(a): to and date.fromisoformat(to) for a, to in m.items() if to != LEFT_OPEN}
                for m in both]

    def left_open(self, category: str, often: bool = False) -> list[date]:
        """Usual days the page says will move, but not to when."""
        return sorted(date.fromisoformat(d) for d, to in _moves(self.entry, category, often).items() if to == LEFT_OPEN)

    def beats_lookup(self, category: str) -> bool:
        """The council's lookup leaves these changes out, so the page is applied to what it says."""
        kinds = self.entry.get("lookup") or []
        return kinds is True or self.names_the_day or category in kinds

    @property
    def names_the_day(self) -> bool:
        """The lookup only says "Fridays", and the dates are counted from that. So it can never know
        about Christmas: whatever it gives is the usual day."""
        return self.entry.get("lookup") == "weekday"


def pages(gss: str | None, read: dict | None = None) -> list[Page]:
    """The council's Christmas timetables: one, or one for each area. Empty when nobody has read its
    page. read: pages read since the last deploy, for councils that weren't in the folder then."""
    entry = _table().get(gss or "") or (read or {}).get(gss or "")
    if not entry:
        return []
    return [Page({**entry, **area}, gss or "") for area in (entry.get("areas") or {"": {}}).values()]


def same_everywhere(gss: str | None) -> Page | None:
    """The page as it applies to any home in the council: all of it, or where each area has a timetable
    of its own, only the stops they share, for the bins its lookup leaves them out for ("lookup").
    North Northamptonshire has no garden waste anywhere until 4 January, and its calendar had it
    down for a home on Tue 29 Dec 2026. None when we can't tell which timetable is theirs."""
    found = pages(gss)
    if len(found) < 2:
        return found[0] if found else None
    first, *rest = [p.entry.get("categories") or {} for p in found]
    kinds = found[0].entry.get("lookup")
    shared = {k: {"moves": {}, "paused": c["paused"]} for k, c in first.items() if c.get("paused")
              and isinstance(kinds, list) and k in kinds and all((o.get(k) or {}).get("paused") == c["paused"] for o in rest)}
    if not shared:
        return None
    entry = {k: v for k, v in _table()[gss].items() if k in ("code", "council", "checked")}
    return Page({**entry, "categories": shared, "lookup": sorted(shared)}, gss)


AREA_KEYS = {"timetable", "moves", "as_usual", "bins", "categories"}
KINDS = {"general", "recycling", "paper", "glass", "food", "garden", "other"}
KEYS = {"code", "council", "checked", "secondary", "calendar", "timetable", "moves", "as_usual", "bins", "areas",
        "categories", "lookup"}


def unsound(entry: dict) -> str:
    """What's wrong with an entry somebody has written, in words. Empty when it can be used."""
    if not isinstance(entry, dict) or not re.fullmatch(r"[EWSN]\d{8}", str(entry.get("code", ""))):
        return "It needs the council's code (E07000207)."
    name = entry.get("council")
    if not name or not re.search(r"\d{4}-\d\d-\d\d, \S+\.\S+", str(entry.get("checked", ""))):
        return f"{name or entry['code']}: say when it was read and which page (\"2026-12-23, example.gov.uk/bins\")."
    extra = set(entry) - KEYS
    if extra:
        return f"{name}: we don't use {', '.join(sorted(extra))}."
    if entry.get("lookup", True) not in (True, "weekday") and not set(entry["lookup"]) <= KINDS:
        return f"{name}: lookup is true, \"weekday\", or a list of the kinds of bin it's true for."
    for part in (entry.get("areas") or {}).values():
        if set(part) - AREA_KEYS:
            return f"{name}: an area can't have {', '.join(sorted(set(part) - AREA_KEYS))}."
    for part in [entry, *(entry.get("areas") or {}).values()]:
        if part.get("timetable") not in (None, *timetables()):
            return f"{name}: there's no timetable called {part['timetable']}."
        cats = part.get("categories") or {}
        if set(cats) - KINDS:
            return f"{name}: we don't know {', '.join(sorted(set(cats) - KINDS))}."
        if any(set(c) - {"moves", "often", "skip", "paused"} for c in cats.values()):
            return f"{name}: a kind of bin only has moves, often, skip and paused."
        try:
            for moves in [part.get("moves") or {}, *(c.get(k) or {} for c in cats.values() for k in ("moves", "often"))]:
                for a, b in moves.items():
                    usual = date.fromisoformat(a)
                    if not date(2026, 12, 14) <= usual <= date(2027, 1, 31):
                        return f"{name}: {a} is outside Christmas."
                    if b not in (None, LEFT_OPEN) and not -10 <= (date.fromisoformat(b) - usual).days <= 31:
                        return f"{name}: {a} can't move to {b}."
            for c in cats.values():
                first, last = map(date.fromisoformat, c.get("paused") or ("2026-12-14", "2026-12-14"))
                [date.fromisoformat(d) for d in c.get("skip", [])]
                if last < first:
                    return f"{name}: that pause ends before it starts."
        except (TypeError, ValueError):
            return f"{name}: every date has to look like 2026-12-25."
    said = {**timetables().get(entry.get("timetable"), {}), **(entry.get("moves") or {})}
    for c in (entry.get("categories") or {}).values():
        said.update(c.get("moves") or {})
    if "2026-12-25" not in {*said, *entry.get("as_usual", [])} and not any(map(entry.get, ("areas", "calendar", "secondary"))):
        return f"{name}: it doesn't say what happens to Christmas Day's bins."
    return ""


# ---- lookups that leave Christmas out ----------------------------------------------------------

def left_out(page: Page, bins: list[tuple[str, set[date], set[date]]], today: date,
             fresh: bool = False, known: bool = False) -> list[dict[date, date | None]]:
    """What a home's calendar has got wrong over Christmas: {the usual day it gives: the day the
    council's page gives instead, None for not at all}, for each of its bins. bins: what the page
    calls each one, the dates in the calendar, and the days it went out on before.

    For the councils whose lookup we've seen do this ("lookup" in the entry), and for any home that
    still has a bin on Christmas Day when the page moves it: nobody has put the changes in for that
    one, so none of its dates have them. Only a bin's usual day moves, going by the weeks the page
    doesn't touch. Any other is a day something has already been moved to, and mustn't go twice.

    known: it had a bin on Christmas Day, before we moved it. fresh: straight from the lookup, so
    nothing has been moved yet. Then it's also given what's missing: on Boxing Day a lookup has
    dropped Fri 25 Dec, and those bins are still to come."""
    closed = {date.fromisoformat(d) for d in CLOSED}
    said = []
    for kind, dates, before in bins:
        first, *other = page.moves(kind, goes_often(dates | before)) or [{}]
        # Garden waste the week it's back: moved like the rest or not, the page can be read both ways
        said.append({d: to for d, to in first.items() if d in closed or all(m.get(d, d) == to for m in other)})
    shut = [{d for d in closed if d in moves and d not in moves.values()} for moves in said]
    known = known or any(dates & days for (_, dates, _), days in zip(bins, shut))
    out: list[dict[date, date | None]] = []
    for (kind, dates, before), moves, days in zip(bins, said, shut):
        if not (known or page.beats_lookup(kind)):
            out.append({})
            continue
        named = fresh and page.names_the_day
        calm = Counter(d.weekday() for d in dates | before if d not in moves and d not in moves.values())
        usual = sorted(d for d in dates if named or d in days or 2 * calm[d.weekday()] >= max(calm.values(), default=1))
        wrong = {d: moves[d] for d in dates if d in moves and (d in usual or moves[d] is None and d not in moves.values())}
        gaps = {7} if named else {(b - a).days for a, b in zip(usual, usual[1:])}
        if fresh and usual and len(gaps) == 1 and 0 < (every := gaps.pop()) <= 28:
            wrong |= {d: to for d, to in moves.items() if to and d <= today <= to and d not in dates
                      and any((u - d).days % every == 0 for u in (usual if named else usual[:1]))}
        out.append(wrong)
    return out


def sent_to(gss: str | None, label: str, category: str, usual: date) -> date | None:
    """The day the council's page moves this bin's usual day to."""
    found = pages(gss)
    return (found[0].moves(found[0].kind(label, category)) or [{}])[0].get(usual) if len(found) == 1 else None


def goes_out(gss: str | None, label: str, usual: date) -> date | None:
    """The day a bin with this usual day goes out by the council's page: the same one when the page
    doesn't move it, None when it says there's no collection."""
    found = pages(gss)
    if len(found) != 1:
        return usual
    kind = found[0].kind(label, categorise(label, gss).value)
    return (found[0].moves(kind) or [{}])[0].get(usual, usual)


def lookup_moves(gss: str | None, items: list, today: date | None = None) -> list:
    """What a council's lookup says, with the Christmas changes it left out."""
    page = same_everywhere(gss)
    if not page:
        return items
    by_bin: dict[str, set[date]] = defaultdict(set)
    for i in items:
        by_bin[i.label].add(i.date)
    bins = [(page.kind(label, categorise(label, gss).value), dates, set()) for label, dates in by_bin.items()]
    wrong = dict(zip(by_bin, left_out(page, bins, today or date.today(), fresh=True)))
    if not any(wrong.values()):
        return items
    out = {}
    for label, d in [*((i.label, i.date) for i in items), *((label, d) for label, w in wrong.items() for d in w)]:
        to = wrong[label].get(d, d)
        if to:
            out.setdefault((label, to), RawCollection(label, to, usual=d if to != d else None))
    return list(out.values())
