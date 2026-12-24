"""
Broxbourne, over plain HTTP: the council's own three-step form (postcode, address, dates), about 2
seconds. The library drives a browser through the same form and sits still for 8 seconds of it, so one
lookup took 15 (24 Dec 2026). That one stays as the fallback.
"""
import re
from datetime import date, datetime

import httpx
from bs4 import BeautifulSoup, Tag

from app.adapters.base import (
    AdapterError,
    LookupInput,
    MissingInput,
    NoCollectionsForAddress,
    RawCollection,
)

SITE = "https://www.broxbourne.gov.uk"
PAGE = SITE + "/bin-collection-date"


def _form(html: str) -> Tag:
    return BeautifulSoup(html, "html.parser").select_one('form[action*="/xfp/form/"]')


def _send(http: httpx.Client, form: Tag, **answers: str) -> str:
    """The form with everything it already holds, and our answers."""
    held = {i["name"]: i.get("value") or "" for i in form.select("input[name]")}
    r = http.post(str(httpx.URL(PAGE).join(form["action"])), data={**held, **answers})
    r.raise_for_status()
    return r.text


def rows(html: str, today: date) -> list[RawCollection]:
    """'Tue 05 Jan' and the bin's name, the next date of each. No date beside it: a bin this home hasn't got."""
    table = next((t for t in BeautifulSoup(html, "html.parser").find_all("table")
                  if "Collection Date" in t.get_text()), None)
    if table is None:
        raise ValueError("no table of dates")
    out = []
    for tr in table.find_all("tr")[1:]:
        day, name = (td.get_text(" ", strip=True) for td in tr.find_all("td")[:2])
        if not day or not name:
            continue
        # The page leaves the year out: it's the nearest one, and the weekday says we've read it right
        when = min((datetime.strptime(f"{day} {y}", "%a %d %b %Y").date() for y in range(today.year - 1, today.year + 2)),
                   key=lambda d: abs(d - today))
        if when.strftime("%a") != day[:3]:
            raise ValueError(f"can't place the date {day!r}")
        if when >= today:
            out.append(RawCollection(name, when))
    return out


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None, today: date | None = None) -> list[RawCollection]:
    if not lookup.uprn:
        raise MissingInput("uprn")
    http = client or httpx.Client(headers={"User-Agent": "Binjamin/1.0 (+https://binjamin.uk)"}, timeout=20,
                                  follow_redirects=True)
    try:
        first = http.get(PAGE)
        first.raise_for_status()
        form = _form(first.text)
        form = _form(_send(http, form, **{form.select_one('input[autocomplete="postal-code"]')["name"]: lookup.postcode,
                                          "callback": form.select_one('button[name="callback"]')["value"]}))
        homes = form.select_one("select")
        values = {re.sub(r"^0+", "", o.get("value") or ""): o.get("value") for o in homes.find_all("option")}
        # Only ever a home that's in the list: given one that isn't, the site shows the last home it was asked about
        home = values.get(lookup.uprn.lstrip("0"))
        if not home:
            raise NoCollectionsForAddress("address not in Broxbourne's list for this postcode")
        found = rows(_send(http, form, **{homes["name"]: home, "next": "Next"}), today or date.today())
    except httpx.HTTPError as e:
        raise AdapterError(f"www.broxbourne.gov.uk: {type(e).__name__}: {e}") from e
    except (KeyError, TypeError, ValueError, AttributeError) as e:  # not the page we know how to read
        raise AdapterError(f"www.broxbourne.gov.uk: its form has changed: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    if not found:
        raise NoCollectionsForAddress("www.broxbourne.gov.uk: nothing coming up for this address")
    return found
