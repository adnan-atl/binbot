"""
Barking and Dagenham, over plain HTTP. The library drives a browser through the council's page, and a pop-up
there now covers its buttons. The page itself asks two JSON addresses: a postcode's homes, then a home's bins.
"""
import re
from datetime import datetime

import httpx

from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection
from app.adapters.shropshire import pick

API = "https://www.lbbd.gov.uk/rest/"


def rows(answer: dict) -> list[RawCollection]:
    out = []
    for b in answer["results"]:
        for day in [b["nextcollection"], *(b.get("futurecollections") or [])]:
            if day:
                out.append(RawCollection(re.sub(r"\s+", " ", b["bin_name"]).strip(), datetime.strptime(day.strip(), "%A %d %B %Y").date()))
    return list(dict.fromkeys(out))


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None) -> list[RawCollection]:
    http = client or httpx.Client(headers={"User-Agent": "Binjamin/1.0 (+https://binjamin.uk)"}, timeout=20,
                                  follow_redirects=True)

    def ask(path: str) -> dict:
        r = http.get(API + path)
        r.raise_for_status()
        return r.json()

    try:
        homes = [{"id": h["id"], "uprn": h["id"], "name": h["address"]} for h in ask(f"bins/{lookup.postcode}")["results"]]
        if not homes:
            raise NoCollectionsForAddress("lbbd.gov.uk: no homes listed for this postcode")
        home = pick(homes, lookup.uprn, lookup.house_number)
        if home is None:
            raise AdapterError("address not in Barking and Dagenham's list for this postcode", retryable=False)
        found = rows(ask(f"bin/{home['id']}"))
    except httpx.HTTPError as e:
        raise AdapterError(f"lbbd.gov.uk: {type(e).__name__}: {e}") from e
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise AdapterError(f"lbbd.gov.uk: its answer has changed: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    if not found:
        raise NoCollectionsForAddress("lbbd.gov.uk: nothing coming up for this address")
    return found
