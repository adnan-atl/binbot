"""
Edinburgh, from the council's own calendar for each home: three plain requests, about two seconds.

The library works the days out from the street's name and a printed calendar for 2025. That ran out in
November 2026, and people in Edinburgh got no days at all. This knows what's booked for the home itself,
Christmas included.
"""
import json
import re
from datetime import datetime

import httpx
from bs4 import BeautifulSoup

from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

PAGE = "https://edinburgh.bartecmunicipal.com/PublicDashboard"
_DATA = "DataUtil.parse.isJson("  # how the page hands its lists to its own script
# "140L Residual" is the size of the bin and the word on the lorry's list
_BINS = (("residual", "General waste"), ("recycling", "Recycling"), ("food", "Food waste"),
         ("garden", "Garden waste"), ("glass", "Glass"))


def _lists(html: str) -> list[list[dict]]:
    out, at = [], html.find(_DATA)
    while at >= 0:
        try:
            out.append(json.JSONDecoder().raw_decode(html, at + len(_DATA))[0])
        except ValueError:
            pass
        at = html.find(_DATA, at + 1)
    return [rows for rows in out if isinstance(rows, list) and rows and isinstance(rows[0], dict)]


def homes(html: str) -> list[dict]:
    return next((rows for rows in _lists(html) if "Premises" in rows[0] and "UPRN" in rows[0]), [])


def pick(rows: list[dict], uprn: str | None, house: str | None) -> str | None:
    """The home's reference: its UPRN, or failing that the one address starting with its number ("14" is
    neither "14A" nor flat "14/3")."""
    refs = {str(int(r["UPRN"])): str(r["Premises"]) for r in rows if r.get("UPRN")}
    if uprn and uprn.lstrip("0") in refs:
        return uprn.lstrip("0")
    starts = re.compile(rf"{re.escape((house or '').strip())}(?![\w/-])", re.I) if (house or "").strip() else None
    found = [ref for ref, address in refs.items() if starts and starts.match(address)]
    return found[0] if len(found) == 1 else None


def label(subject: str) -> str:
    said = re.sub(r"^\d+\s*L\s+", "", subject.strip(), flags=re.I)
    return next((ours for word, ours in _BINS if word in said.lower()), said)


def rows(html: str) -> list[RawCollection]:
    booked = next((r for r in _lists(html) if "Subject" in r[0] and "StartTimeFormatted" in r[0]), [])
    return list(dict.fromkeys(
        RawCollection(label(j["Subject"]), datetime.strptime(j["StartTimeFormatted"], "%d/%m/%Y").date())
        for j in booked if j.get("AppointmentType") == "Job" and "cancel" not in str(j.get("Status", "")).lower()))


def _token(html: str) -> str:
    field = BeautifulSoup(html, "html.parser").select_one("input[name=__RequestVerificationToken]")
    if field is None:
        raise AdapterError("edinburgh.gov.uk: the calendar page has changed", retryable=False)
    return field["value"]


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None) -> list[RawCollection]:
    from app.adapters.overrides import UA

    http = client or httpx.Client(headers={"User-Agent": UA}, timeout=20, follow_redirects=True)

    def ask(handler: str, page: str, **fields) -> str:
        r = http.post(PAGE, params={"handler": handler}, data={
            "SelectedPostcode": lookup.postcode, **fields, "__RequestVerificationToken": _token(page)})
        r.raise_for_status()
        return r.text

    try:
        r = http.get(PAGE)
        r.raise_for_status()
        page = ask("SearchPostcode", r.text)
        home = pick(homes(page), lookup.uprn, lookup.house_number)
        if home is None:
            raise AdapterError("address not in Edinburgh's list for this postcode", retryable=False)
        page = ask("SelectPrem", page, SelectedPremises=home)
    except httpx.HTTPError as e:
        raise AdapterError(f"edinburgh.gov.uk: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    found = rows(page)
    if not found:
        raise NoCollectionsForAddress("edinburgh.gov.uk: nothing booked for this address")
    return found
