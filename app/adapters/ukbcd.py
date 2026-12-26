"""Wraps a UKBinCollectionData council module as a CalendarAdapter."""
import concurrent.futures
import dataclasses
import functools
import importlib
import re
import threading
import json
import logging
from datetime import date, datetime

from app.adapters import newer
from app.adapters.base import (AdapterError, LookupInput, MissingInput, NoCollectionsForAddress,
                               RawCollection, unreachable)
from app.adapters.registry import AdapterSpec
from app.core.config import get_settings

log = logging.getLogger(__name__)

_DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%d %B %Y", "%A %d %B %Y")


def parse_uk_date(s: str) -> date:
    s = s.strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise AdapterError(f"unparseable date: {s!r}", retryable=False)


def example_address(spec: AdapterSpec) -> bool:
    """The page this scraper reads is one fixed home's (a UPRN in the URL that we never replace):
    its dates would go to everyone. Better to ask for the bins by hand."""
    return not (spec.skip_get_url or spec.url_template or spec.placeholder) and \
        re.search(r"(?<!\d)\d{8,12}(?!\d)", spec.url or "") is not None


def _run_module(spec: AdapterSpec, lookup: LookupInput) -> str:
    from uk_bin_collection.uk_bin_collection.collect_data import import_council_module

    settings = get_settings()
    if spec.needs_browser and not settings.selenium_url:
        raise AdapterError("council needs a browser; set SELENIUM_URL", retryable=False)

    if example_address(spec):
        raise AdapterError(f"{spec.module}: its page address is an example home's", retryable=False)

    # Many councils embed the UPRN in the URL (an XXXX placeholder of varying length).
    url = spec.url
    if spec.url_template:
        from urllib.parse import quote

        if not lookup.uprn:
            raise MissingInput("uprn")
        address = lookup.address_line or " ".join(filter(None, [lookup.house_number, lookup.postcode]))
        url = spec.url_template.format(uprn=lookup.uprn, postcode=quote(lookup.postcode or ""),
                                       address=quote(address or ""))
    if spec.placeholder:
        if not lookup.uprn:
            raise MissingInput("uprn")
        url = url.replace(spec.placeholder, lookup.uprn)
    module = (importlib.import_module(f"app.adapters.newer.{spec.module}") if spec.module in newer.COUNCILS
              else import_council_module(spec.module))
    return module.CouncilClass().template_method(
        url,
        postcode=lookup.postcode,
        paon=lookup.house_number,
        # 7 upstream modules (Lancaster, Chichester, Dover, East Ayrshire, Anglesey, Richmond,
        # Midlothian) read the house number as `number`, the rest as `paon`. Send both.
        number=lookup.house_number,
        uprn=lookup.uprn,
        skip_get_url=spec.skip_get_url,
        web_driver=settings.selenium_url or None,
        headless=True,
        local_browser=False,
        dev_mode=False,
    )


_SLOTS: threading.BoundedSemaphore | None = None


def paon_alternatives(house_number: str | None) -> list[str]:
    """Plainer ways to say a house "number" that's really number + building name:
    '26 OLD MUSTARD MILL' -> ['26', 'OLD MUSTARD MILL']; 'Flat 3, 18' -> ['3', '18'].
    Empty for a plain number, or a name with no number in it."""
    hn = (house_number or "").strip()
    nums = re.findall(r"\d+[A-Za-z]?\b", hn)
    if not nums or hn == nums[0]:
        return []
    out = [nums[0]]
    if len(nums) > 1:
        out.append(nums[-1])
    name = re.sub(r"^\s*(flat|apartment|unit)?\s*\d+[A-Za-z]?\s*,?\s*", "", hn, flags=re.I).strip(" ,")
    if name and not name.isdigit():
        out.append(name)
    return [a for i, a in enumerate(out) if a and a != hn and a not in out[:i]]


_DOWN_WORDS = ("planned maintenance", "maintenance in progress", "under maintenance",
               "down for maintenance", "scheduled maintenance", "temporarily unavailable",
               "service unavailable", "site is currently offline", "currently unavailable",
               # Southwark since 11 Nov 2026: "An error has occurred whilst trying to get the
               # collection schedules, please retry later." on a 200 page
               "please retry later", "error has occurred whilst trying to get the collection")


def _page_url(spec: AdapterSpec, lookup: LookupInput) -> str | None:
    """The page the scraper read for this home, when its address is in the URL: a council can
    answer its front page fine and fail on every address lookup (Southwark)."""
    from urllib.parse import quote

    if not lookup.uprn:
        return None
    if spec.url_template:
        address = lookup.address_line or " ".join(filter(None, [lookup.house_number, lookup.postcode]))
        return spec.url_template.format(uprn=lookup.uprn, postcode=quote(lookup.postcode or ""),
                                        address=quote(address or ""))
    if spec.placeholder and spec.url:
        return spec.url.replace(spec.placeholder, lookup.uprn)
    return None


def site_down(url: str | None) -> str | None:
    """'maintenance' or 'HTTP 503' when the council's page is plainly down, else None. Only a
    server error or a maintenance notice counts: a page that refuses us (403) or doesn't answer
    proves nothing here, because the scraper did get an answer a moment ago."""
    if not url or not url.startswith("http"):
        return None
    import httpx

    try:
        r = httpx.get(url, timeout=10, follow_redirects=True,
                      headers={"User-Agent": "Binjamin/1.0 (+https://binjamin.uk)"})
    except Exception:  # noqa: BLE001
        return None
    if r.status_code >= 500:
        return f"HTTP {r.status_code}"
    text = r.text[:20000].lower()
    return "maintenance" if any(w in text for w in _DOWN_WORDS) else None


def _browser_slots() -> threading.BoundedSemaphore:
    global _SLOTS
    if _SLOTS is None:
        _SLOTS = threading.BoundedSemaphore(max(1, get_settings().browser_sessions))
    return _SLOTS


def in_capitals(lookup: LookupInput) -> LookupInput:
    """The house and its address the way Royal Mail writes them, in capitals: that's how councils'
    own address lists have them, and many scrapers look for the house in the list letter for letter.
    Ordnance Survey sent capitals; Ideal Postcodes sends "Rose Cottage", and on its first morning
    (23 Dec 2026) Guildford, working fine, couldn't find a home it had in its list."""
    return dataclasses.replace(lookup, house_number=lookup.house_number and lookup.house_number.upper(),
                               address_line=lookup.address_line and lookup.address_line.upper())


class UKBCDAdapter:
    def __init__(self, spec: AdapterSpec):
        self.spec = spec
        self.name = spec.module

    def validate(self, lookup: LookupInput) -> None:
        if "uprn" in self.spec.requires and not lookup.uprn:
            raise MissingInput("uprn")
        if "house_number" in self.spec.requires and not lookup.house_number:
            raise MissingInput("house_number")

    def fetch(self, lookup: LookupInput, validate: bool = True) -> list[RawCollection]:
        if validate:
            self.validate(lookup)
        lookup = in_capitals(lookup)
        if get_settings().scraper_url:  # production: run it in the locked-down scraper container
            from app.scraper.client import remote_fetch

            return remote_fetch(self.spec, lookup)
        return self.fetch_local(lookup)

    def fetch_local(self, lookup: LookupInput) -> list[RawCollection]:
        """Run the scraper in this process. In production only the scraper container does this.
        A council whose site doesn't answer us (some block cloud servers: Glasgow) is tried once
        more through COUNCIL_PROXY_URL, and remembered so later lookups go straight there."""
        proxy = get_settings().council_proxy_url
        if proxy and not self.spec.needs_browser and self.spec.module in _NEEDS_PROXY:
            return _fetch_via_proxy(self.spec, lookup, proxy)
        try:
            return self._fetch_direct(lookup)
        except AdapterError as e:
            if not proxy or self.spec.needs_browser or not unreachable(str(e)):
                raise
            log.info("%s didn't answer (%s): trying through the proxy", self.spec.module, e)
            items = _fetch_via_proxy(self.spec, lookup, proxy)
            _NEEDS_PROXY.add(self.spec.module)
            return items

    def _fetch_direct(self, lookup: LookupInput) -> list[RawCollection]:
        try:
            return self._fetch_with_retry(lookup)
        except NoCollectionsForAddress as e:
            # A council's maintenance page has no dates on it either, and the scraper reads that
            # as "nothing for this address" (Stroud, 10 Nov 2026). Look at the page before
            # sending the resident to add their bins by hand.
            why = site_down(_page_url(self.spec, lookup)) or site_down(self.spec.url)
            if why:
                raise AdapterError(f"{self.name}: council website is down ({why})") from e
            raise

    def _fetch_with_retry(self, lookup: LookupInput) -> list[RawCollection]:
        from app.adapters.overrides import INPUT_REWRITES

        if self.spec.module in INPUT_REWRITES:  # right scraper, different input (street for number)
            lookup = INPUT_REWRITES[self.spec.module](lookup)
        try:
            return self._fetch_once(lookup)
        except NoCollectionsForAddress:
            # A flat with communal bins: the council has the bins against the building's UPRN
            # (Ealing, 15 Nov 2026: "not found" for the flat, the block has the collections).
            if not (lookup.parent_uprn and lookup.parent_uprn != lookup.uprn
                    and "uprn" in self.spec.requires):
                raise
            log.info("%s: nothing for flat %s, trying its building %s", self.name, lookup.uprn,
                     lookup.parent_uprn)
            return self._fetch_once(dataclasses.replace(lookup, uprn=lookup.parent_uprn))
        except AdapterError as e:
            # "26 OLD MUSTARD MILL" as the house number: many councils' address searches only
            # match the number and find nothing. Try the plainer forms before giving up.
            alts = paon_alternatives(lookup.house_number) if self.spec.needs_house_number else []
            if not alts or unreachable(str(e)) or isinstance(e, MissingInput):
                raise
            for alt in alts[: 1 if self.spec.needs_browser else 2]:
                log.info("%s: no luck with %r, trying %r", self.name, lookup.house_number, alt)
                try:
                    return self._fetch_once(dataclasses.replace(lookup, house_number=alt))
                except AdapterError as e2:
                    if unreachable(str(e2)):
                        raise
            raise

    def _fetch_once(self, lookup: LookupInput) -> list[RawCollection]:
        from app.adapters import barking, binzone, broxbourne, dacorum, edinburgh, flintshire, moray, recollect, shropshire, thurrock, trafford
        from app.adapters.overrides import OVERRIDES

        ours = {**OVERRIDES, "DacorumBoroughCouncil": dacorum.fetch, "EdinburghCityCouncil": edinburgh.fetch,
                "BinBotTrafford": trafford.fetch, "BinBotShropshire": shropshire.fetch,
                "BinBotBroxbourneDirect": broxbourne.fetch,
                "BarkingDagenham": barking.fetch, "FlintshireCountyCouncil": flintshire.fetch,
                "MorayCouncil": moray.fetch, "ThurrockCouncil": thurrock.fetch,
                **{m: functools.partial(recollect.fetch, m) for m in recollect.AREAS},
                **{m: functools.partial(binzone.fetch, m) for m in binzone.SITES}}
        if self.spec.module in ours:  # our own scraper (local fix, or a council the library lacks)
            return ours[self.spec.module](lookup)
        if self.spec.needs_browser:
            # Selenium runs a fixed number of browser sessions; queue for one instead of
            # failing with "could not start a new session" when sign-ups overlap.
            with _browser_slots():
                return self._fetch(lookup)
        return self._fetch(lookup)

    def _fetch(self, lookup: LookupInput) -> list[RawCollection]:
        timeout = get_settings().scrape_timeout_seconds
        # Council modules are synchronous and sometimes hang; isolate with a timeout.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(_run_module, self.spec, lookup)
            try:
                out = fut.result(timeout=timeout)
            except concurrent.futures.TimeoutError as e:
                raise AdapterError(f"{self.name}: timed out after {timeout}s") from e
            except AdapterError:
                raise
            except Exception as e:  # scraper blew up: site changed, blocked, etc.
                raise AdapterError(f"{self.name}: {type(e).__name__}: {e}") from e
        items = parse_output(out)
        return over_new_year(items, date.today()) if self.spec.module in NO_YEAR else items


# Their pages give a day and a month but no year, and the library puts this year on all of them: in
# December every January collection came out a year old. West Suffolk's were all "passed", and Ceredigion
# and Neath Port Talbot quietly lost the January ones (26 Dec 2026). Only councils whose page really has
# no year go here: an old date with its year on is an old page, not next January. The library means to
# put West Oxfordshire's right itself, but compares each date with itself, so it never does.
NO_YEAR = frozenset({"CeredigionCountyCouncil", "MidUlsterDistrictCouncil", "NeathPortTalbotCouncil",
                     "WestOxfordshireDistrictCouncil", "WestSuffolkCouncil"})


def over_new_year(items: list[RawCollection], today: date) -> list[RawCollection]:
    """A date more than half a year gone is the next one with that day and month."""
    def year_on(d: date) -> date:
        if (today - d).days <= 183:
            return d
        try:
            return d.replace(year=d.year + 1)
        except ValueError:  # 29 February
            return d

    return [dataclasses.replace(i, date=year_on(i.date)) for i in items]


def parse_output(out: str | dict) -> list[RawCollection]:
    data = json.loads(out) if isinstance(out, str) else out
    bins = data.get("bins", []) if isinstance(data, dict) else []
    result: list[RawCollection] = []
    for b in bins:
        label = (b.get("type") or b.get("bin_type") or "").strip()
        raw_date = b.get("collectionDate") or b.get("date")
        if not label or not raw_date:
            continue
        result.append(RawCollection(label=label, date=parse_uk_date(str(raw_date))))
    if not result:
        # The council's site answered and lists nothing for this home (a flat on communal bins,
        # a commercial unit): about the address, not the scraper, so it doesn't count against
        # the council's health (Lambeth was marked failing over one such address).
        raise NoCollectionsForAddress("adapter returned no collections")
    return result


# Councils that only answered through the proxy since this process started.
_NEEDS_PROXY: set[str] = set()


def _fetch_via_proxy(spec, lookup: LookupInput, proxy: str) -> list[RawCollection]:
    """Run the scraper in a child process with HTTP(S)_PROXY set: requests and httpx (which the
    library's modules and ours use) pick it up, and nothing else in this process goes through
    the proxy."""
    import os
    import subprocess
    import sys

    from app.scraper.wire import lookup_to_json, result_from_json, spec_to_json

    env = {**os.environ, "HTTP_PROXY": proxy, "HTTPS_PROXY": proxy, "http_proxy": proxy,
           "https_proxy": proxy, "NO_PROXY": "localhost,127.0.0.1,selenium"}
    timeout = get_settings().scrape_timeout_seconds
    try:
        out = subprocess.run([sys.executable, "-m", "app.scraper.proxied"], env=env, timeout=timeout,
                             input=json.dumps({"spec": spec_to_json(spec), "lookup": lookup_to_json(lookup)}),
                             capture_output=True, text=True)
    except subprocess.TimeoutExpired as e:
        raise AdapterError(f"{spec.module}: timed out through the proxy after {timeout}s") from e
    try:
        return result_from_json(json.loads(out.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError) as e:
        raise AdapterError(f"{spec.module}: proxied run failed: {out.stderr[-300:]}") from e

