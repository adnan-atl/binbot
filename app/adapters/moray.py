"""
Moray's bin day finder keeps a page for each year (cal_2026_view.php), with a letter on each collection day.

The library only opens this year's. On 25 Dec 2026, with nothing left to collect before New Year, somebody
joining was told the council had no days for them. From November the next year's is read too. The library also
takes the first address *starting* with the house number, which for "1" can be number 10.
"""
import re
from datetime import date

import httpx
from bs4 import BeautifulSoup

from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

SITE = "https://bindayfinder.moray.gov.uk"
# The names the library gave them: people already have settings under these
BINS = {"B": "Brown Bin", "O": "Glass Container", "G": "Green Bin", "P": "Purple Bin", "C": "Blue Bin"}
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
NEXT_YEAR_FROM = 11  # November
_HOME = re.compile(r"disp_bins\.php\?id=(\d+)")


def pick(html: str, house: str | None) -> str | None:
    """The council's own number for this home, from its answer to a postcode. Only when one home fits."""
    house = (house or "").strip()
    if not house:
        return None
    starts = re.compile(rf"{re.escape(house)}(?![\w-])", re.IGNORECASE)
    found = {m.group(1) for a in BeautifulSoup(html, "html.parser").find_all("a", href=_HOME)
             if (m := _HOME.search(a["href"])) and starts.match(a.get_text(" ", strip=True))}
    return found.pop() if len(found) == 1 else None


def days(html: str, year: int) -> list[RawCollection]:
    """Every collection on a year's page. A day's bins are letters in its class: "day-3 GPC"."""
    out = []
    for month in BeautifulSoup(html, "html.parser").find_all("div", class_="month-container"):
        name, grid = month.select_one(".month-header h2"), month.find("div", class_="days-container")
        if name is None or grid is None or name.get_text(strip=True) not in MONTHS:
            continue
        number = MONTHS.index(name.get_text(strip=True)) + 1
        for day in grid.find_all("div"):
            text, classes = day.get_text(strip=True), day.get("class", [])
            if text.isdigit() and "blank" not in classes:
                letters = dict.fromkeys(c for word in classes for c in word if c in BINS)
                out += [RawCollection(BINS[c], date(year, number, int(text))) for c in letters]
    return out


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None, today: date | None = None) -> list[RawCollection]:
    from app.adapters.overrides import UA

    today = today or date.today()
    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=20, follow_redirects=True)
    try:
        r = http.get(f"{SITE}/refuse_roads.php", params={"pcode": lookup.postcode})
        r.raise_for_status()
        home = pick(r.text, lookup.house_number)
        if home is None:
            raise AdapterError("address not in Moray's list for this postcode", retryable=False)
        found = []
        for year in (today.year, today.year + 1) if today.month >= NEXT_YEAR_FROM else (today.year,):
            r = http.get(f"{SITE}/cal_{year}_view.php", params={"id": home})
            if r.status_code == 404 and year > today.year:
                continue  # next year's isn't out yet
            r.raise_for_status()
            found += days(r.text, year)
    except httpx.HTTPError as e:
        raise AdapterError(f"bindayfinder.moray.gov.uk: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    coming = sorted((c for c in found if c.date >= today), key=lambda c: c.date)
    if not coming:  # communal bins have no calendar there
        raise NoCollectionsForAddress("bindayfinder.moray.gov.uk: no collections for this address")
    return coming
