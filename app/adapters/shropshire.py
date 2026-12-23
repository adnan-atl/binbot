"""
Shropshire, over plain HTTP: the council moved its bin days to a new site in December 2026, and the
library was still reading the old one's page, so nobody there could be looked up (23 Dec 2026). The
new site asks its own two JSON addresses, one for the homes on a postcode and one for a home's bins.
"""
import re
from datetime import date

import httpx

from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

API = "https://bins.shropshire.gov.uk/api/"
COUNCIL = "32"  # what the site calls Shropshire


def pick(homes: list[dict], uprn: str | None, house: str | None) -> dict | None:
    """The home with this UPRN; failing that, the only one whose address starts with this number or name."""
    for home in homes:
        if uprn and str(home.get("uprn") or "").lstrip("0") == uprn.lstrip("0"):
            return home
    starts = re.compile(rf"{re.escape(house.strip())}(?![\w-])", re.IGNORECASE) if (house or "").strip() else None
    found = [h for h in homes if starts and starts.match(h.get("name") or "")]
    return found[0] if len(found) == 1 else None


def rows(answer: dict) -> list[RawCollection]:
    """Each bin's dates still to come. A date that moved has the day it was and the day it is; collections
    already made are marked. "Deliver Black Bags" is a delivery, not something to put out."""
    out = []
    for service in answer["activeServices"] or []:
        name = service["serviceName"].strip()
        if name.lower().startswith("deliver"):
            continue
        for s in service.get("serviceSchedules") or []:
            day = s.get("currentScheduledDate") or s.get("originalScheduledDate")
            if day and not s.get("completedDate"):
                out.append(RawCollection(name, date.fromisoformat(day[:10])))
    return list(dict.fromkeys(out))


def _ask(http: httpx.Client, what: str, **about) -> dict:
    r = http.post(API + what, json={"councilId": COUNCIL, **about})
    r.raise_for_status()
    return r.json()


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None) -> list[RawCollection]:
    from app.adapters.overrides import UA

    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=20, follow_redirects=True)
    try:
        homes = _ask(http, "getPropertySearch", searchQuery=lookup.postcode)["data"]
        if not homes:
            raise NoCollectionsForAddress("bins.shropshire.gov.uk: no homes listed for this postcode")
        home = pick(homes, lookup.uprn, lookup.house_number)
        if home is None:
            raise AdapterError("address not in Shropshire's list for this postcode", retryable=False)
        found = rows(_ask(http, "getCollectionDays", pointId=home["id"], pointType="PointAddress"))
    except httpx.HTTPError as e:
        raise AdapterError(f"bins.shropshire.gov.uk: {type(e).__name__}: {e}") from e
    except (KeyError, TypeError, ValueError, AttributeError) as e:  # not the answer we know how to read
        raise AdapterError(f"bins.shropshire.gov.uk: its answer has changed: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    if not found:
        raise NoCollectionsForAddress("bins.shropshire.gov.uk: nothing coming up for this address")
    return found
