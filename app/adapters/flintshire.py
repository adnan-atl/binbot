"""
Flintshire: the page the library reads, but its site leaves the middle certificate out of its chain. Browsers
fetch that themselves; we carry it. The chain is still checked right up to a trusted root.
"""
import re
import ssl
from datetime import datetime
from pathlib import Path

import certifi
import httpx
from bs4 import BeautifulSoup

from app.adapters.base import AdapterError, LookupInput, MissingInput, NoCollectionsForAddress, RawCollection

PAGE = "https://digital.flintshire.gov.uk/FCC_BinDay/Home/Details2/"
MIDDLE = Path(__file__).resolve().parent.parent / "data" / "sectigo_ov_r36.pem"


def _tls() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    ctx.load_verify_locations(cafile=str(MIDDLE))
    return ctx


def rows(html: str) -> list[RawCollection]:
    """A row a date: "29/12/2026 | Tuesday | Black Bin / Brown Bin". "*New Round* ..." is a notice, not a bin."""
    out = []
    for row in BeautifulSoup(html, "html.parser").select("div.col-md-12.col-xs-12"):
        day, what = row.select_one("div.col-lg-2"), row.select_one("div.col-lg-3")
        if not day or not what or not re.fullmatch(r"\d\d/\d\d/\d{4}", day.get_text(strip=True)):
            continue
        for name in what.get_text(" ", strip=True).split(" / "):
            if name.strip() and not name.strip().startswith("*"):
                out.append(RawCollection(name.strip(), datetime.strptime(day.get_text(strip=True), "%d/%m/%Y").date()))
    return list(dict.fromkeys(out))


def fetch(lookup: LookupInput, *, client: httpx.Client | None = None) -> list[RawCollection]:
    if not lookup.uprn:
        raise MissingInput("uprn")
    http = client or httpx.Client(headers={"User-Agent": "Binjamin/1.0 (+https://binjamin.uk)"}, timeout=20, verify=_tls())
    try:
        r = http.get(PAGE + lookup.uprn)
        r.raise_for_status()
    except httpx.HTTPError as e:
        raise AdapterError(f"flintshire.gov.uk: {type(e).__name__}: {e}") from e
    finally:
        if client is None:
            http.close()
    if "Date of Collection" not in r.text:
        raise AdapterError("flintshire.gov.uk: its page has changed")
    if not (found := rows(r.text)):
        raise NoCollectionsForAddress("flintshire.gov.uk: no dates for this address")
    return found
