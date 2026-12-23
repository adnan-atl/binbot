"""
Dacorum, over plain HTTP: the council's own form in three requests, about a second. The library
drives a browser through the same form. On 22 Dec 2026 that timed out for everyone, and it picks the
first address *containing* the house number, which for "1" is most of the street.
"""
import re
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

PAGE = "https://webapps.dacorum.gov.uk/bincollections/"
_F = "ctl00$MainContent$"
_DAY = re.compile(r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4}")


def _form(html: str) -> tuple[BeautifulSoup, dict]:
    """The page, and the hidden state it wants sent back."""
    page = BeautifulSoup(html, "html.parser")
    return page, {i["name"]: i.get("value", "") for i in page.select("form input[type=hidden]") if i.get("name")}


def pick(options: list[tuple[str, str]], uprn: str | None, house: str | None) -> str | None:
    """options: (value, address). The value ends with the home's UPRN; failing that, the number the
    address starts with."""
    for value, _ in options:
        if uprn and value.rsplit(";", 1)[-1].strip() == uprn.lstrip("0"):
            return value
    starts = re.compile(rf"{re.escape((house or '').strip())}(?![\w-])", re.I) if (house or "").strip() else None
    found = [value for value, address in options if starts and starts.match(address)]
    return found[0] if len(found) == 1 else None


def rows(page: BeautifulSoup) -> list[RawCollection]:
    """Each bin's name with its next dates under it. The page repeats some of them."""
    panel, out, label = page.find(id="MainContent_updPnl"), [], ""
    for tag in panel.find_all(["strong", "div"]) if panel else []:
        text = tag.get_text(" ", strip=True)
        if tag.name == "strong":
            label = text
        elif not tag.find("div") and _DAY.fullmatch(text):
            out.append(RawCollection(label, datetime.strptime(text, "%a, %d %b %Y").date()))
    return list(dict.fromkeys(out))


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None) -> list[RawCollection]:
    from app.adapters.overrides import UA

    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=20, follow_redirects=True)
    try:
        r = http.get(PAGE)
        r.raise_for_status()
        _, state = _form(r.text)
        r = http.post(PAGE, data={**state, f"{_F}txtBxPCode": lookup.postcode, f"{_F}btnFindAddr": "Find me"})
        r.raise_for_status()
        page, state = _form(r.text)
        homes = [(o.get("value", ""), o.get_text(" ", strip=True)) for o in page.select("#lstBxAddrList option")]
        home = pick(homes, lookup.uprn, lookup.house_number)
        if home is None:
            raise AdapterError("address not in Dacorum's list for this postcode", retryable=False)
        r = http.post(PAGE, data={**state, f"{_F}txtBxPCode": lookup.postcode, f"{_F}lstBxAddrList": home,
                                  f"{_F}btnGetSchedules": "Continue"})
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise AdapterError(f"dacorum.gov.uk: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    found = rows(_form(r.text)[0])
    if not found:  # flats and the High Street: "this service is not yet available to you"
        raise NoCollectionsForAddress("dacorum.gov.uk: no schedule for this address")
    return found
