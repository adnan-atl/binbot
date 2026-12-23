"""
What each council's own Christmas page says moves: one entry a council in app/data/christmas (its
README says how to write one). Used three ways:
  - calendars residents enter by hand: stored into the rule's "moves" when it's saved, so the form
    shows them filled in and the resident can still change any of them
  - a few councils whose lookup leaves the changes out ("lookup" in the entry)
  - checking that a council's calendar agrees with its page before a list goes out (xmas_check.py)

A page can also be read while Binjamin is running (jobs.read_pages). Those are only ever used for the
check, never to change a date, until they're in the folder.
"""
import json
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path

from app.adapters.manual import MAX_MOVE_DAYS
from app.services.normalize import categorise, colour_of, council_colour

FOLDER = Path(__file__).resolve().parent.parent / "data" / "christmas"
SEASON = "2026-12-14"  # nothing before this matters to a bin typed in now
LEFT_OPEN = "unknown"  # the page says this day moves, but not to when (or not for which homes)
CLOSED = ("2026-12-25", "2027-01-01")


@lru_cache(maxsize=1)
def _table() -> dict[str, dict]:
    """{council code: what its page says}."""
    return {entry["code"]: entry for path in sorted(FOLDER.glob("[a-z].json"))
            for entry in json.loads(path.read_text(encoding="utf-8"))}


@lru_cache(maxsize=1)
def timetables() -> dict[str, dict]:
    """The handful of tables most councils use, by name ("a_day_later")."""
    return json.loads((FOLDER / "_timetables.json").read_text(encoding="utf-8"))


def _moves(entry: dict, category: str) -> dict[str, str | None]:
    """{usual day: new day, None for no collection, or "unknown"} for one kind of bin, with the
    entry's timetable, pause and skipped days written out."""
    cat = entry.get("categories", {}).get(category, {})
    moves = dict(cat["moves"]) if "moves" in cat else {**timetables().get(entry.get("timetable"), {}),
                                                       **entry.get("moves", {})}
    moves.update({d: None for d in cat.get("skip", [])})
    if cat.get("paused"):
        d, last = map(date.fromisoformat, cat["paused"])
        while d <= last:
            moves[d.isoformat()] = None
            d += timedelta(days=1)
    return moves


def has_table(gss: str | None) -> bool:
    """Its page has been read and gives the new days, the same ones for the whole council."""
    entry = _table().get(gss or "") or {}
    return bool(entry) and not entry.get("areas") and any(k in entry for k in ("timetable", "moves"))


def council_moves(gss: str | None, category: str) -> dict:
    """{usual date: new date, or None for no collection} for this council and kind of bin."""
    entry = _table().get(gss or "")
    if not entry or entry.get("areas"):  # which area a home is in, only its own calendar knows
        return {}
    out = {}
    for d, to in _moves(entry, category).items():
        if d < SEASON or to == LEFT_OPEN and d not in CLOSED:
            continue
        if to == LEFT_OPEN:  # nobody comes that day, and we can't say when they will
            out[d] = None
            continue
        # Weeks later is this one missed and the next one as usual (York's recycling, 25 Dec to 8 Jan)
        weeks = to and abs((date.fromisoformat(to) - date.fromisoformat(d)).days) > MAX_MOVE_DAYS
        out[d] = None if weeks else to
    return out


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
        if not colour or not _JUST_A_COLOUR.fullmatch(label.strip().lower()):
            return category
        told = self.entry.get("bins", {}).get(colour)
        if told:
            return told
        kinds = [k for k in ("recycling", "general", "food", "garden")
                 if council_colour(_NEW_CODES.get(self.gss, self.gss), k) == colour]
        return kinds[0] if len(kinds) == 1 else category

    def moves(self, category: str) -> list[dict[date, date | None]] | None:
        """{usual day: the day it goes out instead, or None for not at all} for one kind of bin.
        Two when the page can be read two ways (garden waste after a pause: moved like the rest, or
        back to normal). None when it doesn't say: garden waste has its own rules nearly everywhere,
        so an entry has to mention it ("garden": {} when it moves with the rest)."""
        cats = self.entry.get("categories", {})
        if category == "garden" and "garden" not in cats:
            return None
        both = [_moves(self.entry, category)]
        cat = cats.get(category, {})
        if "paused" in cat and "moves" not in cat:
            both.append(_moves({"categories": {category: cat}}, category))
        return [{date.fromisoformat(a): to and date.fromisoformat(to) for a, to in m.items() if to != LEFT_OPEN}
                for m in both]

    def left_open(self, category: str) -> list[date]:
        """Usual days the page says will move, but not to when."""
        return sorted(date.fromisoformat(d) for d, to in _moves(self.entry, category).items() if to == LEFT_OPEN)

    def beats_lookup(self, category: str) -> bool:
        """The council's lookup leaves these changes out, so the page is applied to what it says."""
        kinds = self.entry.get("lookup") or []
        return kinds is True or category in kinds


def pages(gss: str | None, read: dict | None = None) -> list[Page]:
    """The council's Christmas timetables: one, or one for each area. Empty when nobody has read its
    page. read: pages read since the last deploy, for councils that weren't in the folder then."""
    entry = _table().get(gss or "") or (read or {}).get(gss or "")
    if not entry:
        return []
    return [Page({**entry, **area}, gss or "") for area in (entry.get("areas") or {"": {}}).values()]


AREA_KEYS = {"timetable", "moves", "as_usual", "bins", "categories"}
KINDS = {"general", "recycling", "paper", "glass", "food", "garden", "other"}
KEYS = {"code", "council", "checked", "secondary", "calendar", "timetable", "moves", "as_usual", "bins", "areas",
        "categories"}


def unsound(entry: dict) -> str:
    """What's wrong with an entry somebody has written, in words. Empty when it can be used."""
    if not isinstance(entry, dict) or not re.fullmatch(r"[EWSN]\d{8}", str(entry.get("code", ""))):
        return "It needs the council's code (E07000207)."
    name = entry.get("council")
    if not name or not re.search(r"\d{4}-\d\d-\d\d, \S+\.\S+", str(entry.get("checked", ""))):
        return f"{name or entry['code']}: say when it was read and which page (\"2026-12-23, example.gov.uk/bins\")."
    extra = set(entry) - KEYS - {"lookup"}
    if extra:
        return f"{name}: we don't use {', '.join(sorted(extra))}."
    for part in (entry.get("areas") or {}).values():
        if set(part) - AREA_KEYS:
            return f"{name}: an area can't have {', '.join(sorted(set(part) - AREA_KEYS))}."
    for part in [entry, *(entry.get("areas") or {}).values()]:
        if part.get("timetable") not in (None, *timetables()):
            return f"{name}: there's no timetable called {part['timetable']}."
        cats = part.get("categories") or {}
        if set(cats) - KINDS:
            return f"{name}: we don't know {', '.join(sorted(set(cats) - KINDS))}."
        if any(set(c) - {"moves", "skip", "paused"} for c in cats.values()):
            return f"{name}: a kind of bin only has moves, skip and paused."
        try:
            for moves in [part.get("moves") or {}, *((c.get("moves") or {}) for c in cats.values())]:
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


def lookup_moves(gss: str | None, items: list) -> list:
    """A few councils' lookups go on showing the usual days over Christmas (Barnet, Dec 2026: Thu 24
    Dec, when the crews came on Wed 23). Entries marked "lookup" are applied to what they say. A date
    only moves if the same bin has another one on that weekday: that's how we know it's the usual
    day, and it stops a second move once the council has put its changes in."""
    page = next(iter(pages(gss)), None)
    if page is None or not page.entry.get("lookup"):
        return items
    by_bin: dict[str, set[date]] = defaultdict(set)
    for i in items:
        by_bin[i.label].add(i.date)
    out = []
    for i in items:
        kind = page.kind(i.label, categorise(i.label, gss).value)
        moves = (page.moves(kind) or [{}])[0] if page.beats_lookup(kind) else {}
        to = moves.get(i.date, i.date)
        if to is None:
            continue
        usual = any(d != i.date and d.weekday() == i.date.weekday() for d in by_bin[i.label])
        out.append(replace(i, date=to) if usual else i)
    return out
