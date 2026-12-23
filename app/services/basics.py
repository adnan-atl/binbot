"""
Which bins a council collects and how often, for councils whose checker we can't use
(registry.BLOCKED). Somebody joining there only gives their day and the next date for each bin,
not five answers a bin.

It's what the council publishes for everybody (app/data/bin_basics.json), never a home's own
dates: those come from the resident, who sees the whole week and says yes before anything is booked.
"""
import json
from functools import lru_cache
from pathlib import Path

from app.services import holidays
from app.services.normalize import council_colour, council_colour_options

_FILE = Path(__file__).resolve().parent.parent / "data" / "bin_basics.json"


@lru_cache
def _basics() -> dict:
    return {k: v for k, v in json.loads(_FILE.read_text()).items() if not k.startswith("_")}


def _bin(gss: str, category: str, label: str, often: str) -> dict:
    # The usual days Christmas moves, and to when: the dates offered are the ones the lorry comes
    # on, so they match what the council's own checker shows.
    return {"category": category, "label": label, "frequency": often,
            "colour": council_colour(gss, category),
            "colour_options": council_colour_options(gss, category),
            "moves": holidays.council_moves(gss, category)}


def quick_start(gss: str | None) -> dict | None:
    """What the website needs to ask only the day and the dates. None: we don't know this council's bins."""
    entry = _basics().get(gss or "")
    if not entry:
        return None
    garden = entry.get("garden")
    return {
        "bins": [_bin(gss, b["category"], b["label"], b["often"]) for b in entry["bins"]],
        "garden": {**_bin(gss, "garden", "Garden waste", garden["often"]), "goes_with": garden.get("with")}
        if garden else None,
    }
