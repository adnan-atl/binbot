"""
South Oxfordshire and Vale of White Horse, over plain HTTP: one "binzone" page for each council, about a
second. It shows a home's next two visits as a weekday and a day of the month, with no year. The library
reads them as this year's and rolls a past one on by fortnights: "Tuesday 5 January" became Monday 4 January,
every January date a day early (23 Dec 2026), and Vale's were dropped. The weekday says which year it is.
"""
import re
from datetime import date, datetime, timedelta

import httpx
from bs4 import BeautifulSoup

from app.adapters.base import (
    AdapterError,
    LookupInput,
    MissingInput,
    NoCollectionsForAddress,
    RawCollection,
)

SITES = {"SouthOxfordshireCouncil": ("https://eform.southoxon.gov.uk/ebase/BINZONE_DESKTOP.eb", "SOUTH"),
         "ValeofWhiteHorseCouncil": ("https://eform.whitehorsedc.gov.uk/ebase/BINZONE_DESKTOP.eb", "VALE")}
_DAY = re.compile(r"(Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day \d{1,2} [A-Z][a-z]+")
_NOTE = re.compile(r"no |extra|.*don.t ", re.IGNORECASE)  # "No garden waste collection due to Christmas" isn't a bin


def when(text: str, today: date) -> date:
    """"Tuesday 5 January": the nearest one that is a Tuesday."""
    found = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            d = datetime.strptime(f"{text} {year}", "%A %d %B %Y").date()
        except ValueError:  # 29 February
            continue
        if d.strftime("%A") == text.split()[0]:
            found.append(d)
    if not found:
        raise AdapterError(f"binzone: {text!r} is no day near now", retryable=False)
    return min(found, key=lambda d: abs(d - today))


def _on_other_days(d: date) -> bool:
    """A week with a bank holiday, or Christmas, when bins go on days only the page knows."""
    from uk_bin_collection.uk_bin_collection.common import is_holiday

    monday = d - timedelta(days=d.weekday())
    return (d.month, d.day) >= (12, 24) or (d.month, d.day) <= (1, 17) or \
        any(is_holiday(monday + timedelta(days=n)) for n in range(5))


def visits(html: str, today: date) -> list[RawCollection]:
    out, seen = [], False
    for box in BeautifulSoup(html, "html.parser").select("div.binextra"):
        said = list(box.stripped_strings)
        at = next((i for i, s in enumerate(said) if _DAY.match(s)), None)
        if at is None:
            continue
        seen = True
        d = when(_DAY.match(said[at]).group(), today)
        if d < today:
            # Earlier this fortnight. The next is two weeks on, unless this one or that one is on a changed day
            d += timedelta(days=14)
            if at or d < today or _on_other_days(d):
                continue
        bins = []
        for s in said[at + 1:]:
            if _NOTE.match(s):
                break
            bins.append(s)
        out += [RawCollection(b.strip().capitalize(), d) for b in re.split(r",| and ", " ".join(bins)) if b.strip()]
    if seen and not out:
        raise AdapterError("binzone: only days gone by, and the next are on changed days")
    return sorted(dict.fromkeys(out), key=lambda c: c.date)


def fetch(module: str, lookup: LookupInput, *, client: httpx.Client | None = None,
          today: date | None = None) -> list[RawCollection]:
    from app.adapters.overrides import UA

    if not lookup.uprn:
        raise MissingInput("uprn")
    url, tag = SITES[module]
    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=20, follow_redirects=True)
    try:
        http.get(url, params={"SOVA_TAG": tag, "ebd": "0"})  # without a session first, it often says 403
        http.cookies.set("SVBINZONE", f"{tag}%3AUPRN%40{lookup.uprn.lstrip('0')}")
        r = http.get(url, params={"SOVA_TAG": tag, "ebd": "0"})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise AdapterError(f"binzone: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    found = visits(r.text, today or date.today())
    if not found:
        raise NoCollectionsForAddress("binzone: no collections for this address")
    return found
