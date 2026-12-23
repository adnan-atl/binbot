"""
Which addresses are in a postcode, from the ONS UPRN Directory: free, published every few months, and only
numbers (a postcode, and the reference number of each address in it). No paid address search.

The file is over 1 GB for the whole country, so only the regions asked for are read, a few MB at a time,
and nothing is kept on disk. Contains OS data (Crown copyright) and Royal Mail data, under the Open
Government Licence: ons.gov.uk/methodology/geography/licences.
"""
import csv
import io
import time
import zipfile
from collections import defaultdict

import httpx

# September 2026. A new edition has a new id: search "ONS UPRN Directory" on geoportal.statistics.gov.uk
DIRECTORY = "https://www.arcgis.com/sharing/rest/content/items/4198f5e0d6654d8a9661d0c15d4f912b/data"
AT_ONCE = 4 << 20
LINK_LASTS = 400  # seconds: it sends us to a link that stops working after ten minutes


class FarFile(io.RawIOBase):
    """A file on somebody's site, read a piece at a time."""

    def __init__(self, url: str, client: httpx.Client):
        self.url, self.client = url, client
        self.link, self.since, self.at = "", 0.0, 0
        self.size = int(self._piece(0, 0).headers["content-range"].split("/")[1])

    def _piece(self, first: int, last: int) -> httpx.Response:
        for _ in range(4):
            if not self.link or time.monotonic() - self.since > LINK_LASTS:
                r = self.client.get(self.url, follow_redirects=False)
                self.link, self.since = r.headers.get("location", self.url), time.monotonic()
            r = self.client.get(self.link, headers={"Range": f"bytes={first}-{last}"})
            if r.status_code == 206:
                return r
            self.link = ""
        raise OSError(f"the ONS directory answered {r.status_code}")

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.at

    def seek(self, offset: int, whence: int = 0) -> int:
        self.at = {0: 0, 1: self.at, 2: self.size}[whence] + offset
        return self.at

    def readinto(self, into) -> int:
        last = min(self.at + len(into), self.size) - 1
        if last < self.at:
            return 0
        got = self._piece(self.at, last).content
        into[:len(got)] = got
        self.at += len(got)
        return len(got)


def postcodes(file, region: str, councils: set[str]) -> dict[tuple[str, str], list[str]]:
    """{(council, postcode): its UPRNs} for these councils, out of one region's part of the directory."""
    out = defaultdict(list)
    with zipfile.ZipFile(file) as z:
        name = next(n for n in z.namelist() if n.endswith(f"_{region}.csv"))
        with z.open(name) as f:
            rows = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig"))
            head = next(rows)
            uprn, postcode = head.index("UPRN"), head.index("PCDS")
            council = next(i for i, h in enumerate(head) if h.startswith("LAD") and h.endswith("CD"))
            for row in rows:
                if row[council] in councils and row[postcode]:
                    out[row[council], row[postcode].strip()].append(row[uprn].strip())
    return out


def read(region: str, councils: set[str]) -> dict[tuple[str, str], list[str]]:
    with httpx.Client(timeout=60) as client:
        return postcodes(io.BufferedReader(FarFile(DIRECTORY, client), AT_ONCE), region, councils)
