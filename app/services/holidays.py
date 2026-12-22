"""Council-wide Christmas and New Year changes (app/data/holiday_moves.json) for calendars
residents enter by hand. Stored into the rule's "moves" when it's saved, so the form shows them
filled in and the resident can still change any of them."""
import json
from collections import defaultdict
from dataclasses import replace
from datetime import date
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=1)
def _table() -> dict:
    path = Path(__file__).resolve().parent.parent / "data" / "holiday_moves.json"
    return json.loads(path.read_text(encoding="utf-8"))


def council_moves(gss: str | None, category: str) -> dict:
    """{usual date: new date, or None for no collection} for this council and kind of bin."""
    entry = _table().get(gss or "")
    if not entry:
        return {}
    cat = entry.get("categories", {}).get(category, {})
    moves = dict(cat.get("moves", entry.get("moves", {})))
    moves.update({d: None for d in cat.get("skip", [])})
    return moves


def lookup_moves(gss: str | None, items: list) -> list:
    """A few councils' lookups go on showing the usual days over Christmas (Barnet, Dec 2026: Thu 24
    Dec, when the crews came on Wed 23). Entries marked "lookup" are applied to what they say. A date
    only moves if the same bin has another one on that weekday: that's how we know it's the usual
    day, and it stops a second move once the council has put its changes in."""
    entry = _table().get(gss or "") or {}
    if not entry.get("lookup"):
        return items
    moves = {date.fromisoformat(a): date.fromisoformat(b) for a, b in entry["moves"].items()}
    by_bin: dict[str, set[date]] = defaultdict(set)
    for i in items:
        by_bin[i.label].add(i.date)

    def moved(i):
        usual = any(d != i.date and d.weekday() == i.date.weekday() for d in by_bin[i.label])
        return replace(i, date=moves[i.date]) if usual and i.date in moves else i

    return [moved(i) for i in items]
