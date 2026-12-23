"""
Councils whose bin days come from ReCollect: Nottingham (its own service was switched off) and Bassetlaw.
Its search is by words, over the whole council: "1" also finds number 10, and a street by itself finds
nothing. So we ask within the postcode, for the number and the street, and take a home only when exactly
one address starts with them.
"""
import re
from datetime import date, timedelta

import httpx

from app.adapters.base import AdapterError, LookupInput, MissingInput, NoCollectionsForAddress, RawCollection

API = "https://api.eu.recollect.net/api"
AREAS = {"NottinghamCityCouncil": ("NottinghamCityCoun", "waste"),  # module: (area, service its search uses)
         "BassetlawDistrictCouncil": ("BassetlawUK", "50015")}
AHEAD = timedelta(days=90)


def _words(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", (text or "").upper()).strip()


def wanted(lookup: LookupInput) -> list[str]:
    """How this home's address may start: "10 DOWNING STREET", "FLAT 2 10 DOWNING STREET"."""
    from app.adapters.overrides import street_parts

    house, line = _words(lookup.house_number), _words(lookup.address_line)
    out = []
    if line:
        streets = [_words(s) for s in street_parts(lookup.address_line)]
        whole = next((line[:line.index(s) + len(s)] for s in streets if s in line and re.search(r"\d", line[:line.index(s)])), "")
        out += [whole] + [f"{house} {s}" for s in streets if house and s != house]
    if re.search(r"[A-Z]{3}", house):  # a name, or already "10 Downing Street"
        out.append(house)
    return list(dict.fromkeys(w for w in out if w))


def pick(parcels: list[dict], start: str, postcode: str) -> str | None:
    """The one home whose address starts with these words and ends with the postcode."""
    found = {p["place_id"] for p in parcels if p.get("type") == "parcel" and p.get("place_id")
             and f"{_words(p.get('name'))} ".startswith(f"{start} ")
             and _words(p.get("name")).replace(" ", "").endswith(_words(postcode).replace(" ", ""))}
    return found.pop() if len(found) == 1 else None


def rows(answer: dict) -> list[RawCollection]:
    out = [RawCollection((f.get("subject") or f["name"]).strip(), date.fromisoformat(e["day"]))
           for e in answer["events"] for f in e.get("flags") or [] if f.get("event_type") == "pickup"]
    return list(dict.fromkeys(out))


def fetch(module: str, lookup: LookupInput, *, client: httpx.Client | None = None,
          today: date | None = None) -> list[RawCollection]:
    area, service = AREAS[module]
    starts, today = wanted(lookup), today or date.today()
    if not starts:
        raise MissingInput("the street as well as the house number")
    http = client or httpx.Client(headers={"User-Agent": "Binjamin/1.0 (+https://binjamin.uk)"}, timeout=20)

    def ask(path: str, **params):
        r = http.get(f"{API}/{path}", params={"locale": "en-GB", **params})
        r.raise_for_status()
        return r.json()

    search = f"areas/{area}/services/{service}/address-suggest"
    try:
        postcodes = [q for q in ask(search, q=lookup.postcode) if q.get("type") == "place_qualifier"
                     and _words(q.get("name")).replace(" ", "") == _words(lookup.postcode).replace(" ", "")]
        if len(postcodes) != 1:
            raise NoCollectionsForAddress(f"{area}: that postcode isn't in its list")
        home = None
        for start in starts:
            parcels = ask(search, q=start, place_qualifier_id=postcodes[0]["qualifier_id"])
            home = pick(parcels, start, lookup.postcode)
            if home:
                service = next(p["service_id"] for p in parcels if p.get("place_id") == home)
                break
        if home is None:
            raise AdapterError(f"{area}: no single address like that in its list", retryable=False)
        found = rows(ask(f"places/{home}/services/{service}/events", nomerge="1", hide="reminder_only",
                         after=today.isoformat(), before=(today + AHEAD).isoformat()))
    except httpx.HTTPError as e:
        raise AdapterError(f"{area}: {type(e).__name__}: {e}") from e
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise AdapterError(f"{area}: its answer has changed: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    if not found:
        raise NoCollectionsForAddress(f"{area}: nothing coming up for this address")
    return found
