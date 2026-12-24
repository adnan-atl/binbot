"""Postcode -> council (GSS code) and postcode -> addresses (UPRN)."""
import logging
import re
import threading
import time
from collections import deque
from dataclasses import dataclass

import httpx

from app.core.config import get_settings

log = logging.getLogger(__name__)
_PC = re.compile(r"^([A-Z]{1,2}\d[A-Z\d]?)\s*(\d[A-Z]{2})$")


class BadPostcode(ValueError):
    pass


def normalise_postcode(raw: str) -> str:
    s = re.sub(r"\s+", "", raw.upper())
    m = _PC.match(s)
    if not m:
        raise BadPostcode(raw)
    return f"{m.group(1)} {m.group(2)}"


@dataclass
class PostcodeInfo:
    postcode: str
    gss_code: str
    district: str
    lat: float | None
    lng: float | None


@dataclass
class AddressHit:
    uprn: str | None
    line: str
    house_number: str | None
    parent_uprn: str | None = None  # a flat's building (OS Places PARENT_UPRN)
    locality: str | None = None  # the place inside the post town: Petts Wood, whose post town is Orpington


# Postcodes don't move councils and addresses barely change, so keep both for a day. A sign-up asks
# for the same postcode up to three times (council check, address list, start), and an address list
# costs money.
_TTL = 24 * 3600
_cache: dict[tuple[str, str], tuple[float, object]] = {}
_searched: dict[tuple[str, str], float] = {}  # (who, postcode) -> when they searched for it


def _cached(kind: str, pc: str, fn):
    hit = _cache.get((kind, pc))
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    return _keep(kind, pc, fn())


def _keep(kind: str, pc: str, val):
    if len(_cache) > 20_000:
        _cache.clear()
    _cache[(kind, pc)] = (time.monotonic(), val)
    return val


def lookup_postcode(postcode: str) -> PostcodeInfo:
    s = get_settings()
    pc = normalise_postcode(postcode)
    if s.demo_mode:
        from app.services.demo import demo_postcode

        return demo_postcode(pc)
    return _cached("pc", pc, lambda: _fetch_postcode(s, pc))


def _fetch_postcode(s, pc: str) -> PostcodeInfo:
    r = httpx.get(f"{s.postcodes_io_url}/postcodes/{pc.replace(' ', '%20')}", timeout=10)
    if r.status_code == 404:
        raise BadPostcode(pc)
    r.raise_for_status()
    res = r.json()["result"]
    return PostcodeInfo(
        postcode=res["postcode"],
        gss_code=res["codes"]["admin_district"],
        district=res["admin_district"],
        lat=res.get("latitude"),
        lng=res.get("longitude"),
    )


def _paon(line: str) -> str | None:
    """Best-effort house number / name from the first address line."""
    m = re.match(r"^\s*((?:flat|apartment|unit)\s*\S+[, ]+)?(\d+[A-Za-z]?)", line, re.I)
    if m:
        return (m.group(1) or "").strip(", ") + (" " if m.group(1) else "") + m.group(2)
    return line.split(",")[0].strip() or None


def os_door(dpa: dict) -> str | None:
    """
    What a council search box expects as "house number": the street door, not the flat.
    OS Places splits the address for us, so use its fields instead of parsing the string:
    "FLAT 3, 18 ELM ROAD" -> "18"; "ROSE COTTAGE, ELM ROAD" -> "ROSE COTTAGE".
    """
    num = (dpa.get("BUILDING_NUMBER") or "").strip()
    name = (dpa.get("BUILDING_NAME") or "").strip()
    return num or name or _paon(dpa.get("ADDRESS", ""))


def lookup_addresses(postcode: str, paid_ok: bool = True, asker: str = "") -> list[AddressHit]:
    """
    Addresses with UPRNs for a postcode, from ADDRESS_PROVIDER, then ADDRESS_FALLBACK when
    the first errors (outage, rate limit, bad key) or has nothing for the postcode (a new
    build one dataset has and the other doesn't yet):
      ideal_postcodes  Ideal Postcodes (UPRN; about 4p a postcode)
      os_places        Ordnance Survey Places API (UPRN; about 3p, once they've opened our account for
                       live use. Their free trial isn't for that, and ran out on 23 Dec 2026)
    They all charge, so a lookup is for somebody who needs it: joining, still without their days, or
    whose days are in dispute (split.py). Routine checks pass paid_ok=False, and get what somebody's
    own search found there in the last day, or nothing. Asking a council again about a home we know
    needs none of this. What the worker may pay for has a ceiling (jobs.may_pay).
    `asker` is the person searching. A search belongs to them (Ideal Postcodes' rule, 10 Nov 2026):
    they can have the same answer again, and the next person on the street gets a search of their own.
    If both come back empty the sign-up still works: the resident types a house number,
    and councils that need a UPRN go to the neighbours or manual entry.
    """
    s = get_settings()
    pc = normalise_postcode(postcode)
    if s.demo_mode:
        from app.services.demo import demo_addresses

        return demo_addresses(pc)
    from app.services import jobs

    known = _looked_up(pc)
    theirs = not asker or time.monotonic() - _searched.get((asker, pc), float("-inf")) < _TTL
    if (known and theirs) or not paid_ok:
        return known
    if ASKED_BY == "worker" and not jobs.may_pay(pc):
        return []
    out = _fetch_addresses(s, pc)
    if out:  # never remember "nothing": the provider may be down
        _keep("addr", pc, out)
        if len(_searched) > 20_000:
            _searched.clear()
        _searched[(asker, pc)] = time.monotonic()
    return out


def _looked_up(pc: str) -> list[AddressHit]:
    hit = _cache.get(("addr", pc))
    return hit[1] or [] if hit and time.monotonic() - hit[0] < _TTL else []


def _plain(text: str | None) -> str:
    text = re.sub(r"['\u2018\u2019`]", "", (text or "").lower())  # "Miller's Lane" is MILLERS LANE on every list
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def find_home(typed: str | None, hits: list[AddressHit]) -> AddressHit | None:
    """The one address somebody meant by what they typed: "12", "12 High Street", "Rose Cottage". None
    when nothing fits, or more than one does (every flat at number 12): no home beats the wrong one."""
    want = _plain(typed)
    if not want:
        return None
    hits = [h for h in hits if h.uprn]
    found = [h for h in hits if _plain(h.house_number) == want] or [
        h for h in hits if _plain(h.line).startswith(want + " ")]
    return found[0] if len(found) == 1 else None


def cached_parent_uprn(postcode: str, uprn: str | None) -> str | None:
    """The building a flat belongs to, from the address list the resident just picked from.
    Cache only: never a paid lookup for this."""
    if not uprn:
        return None
    return next((a.parent_uprn for a in _looked_up(normalise_postcode(postcode)) if a.uprn == uprn), None)


def cached_locality(postcode: str, uprn: str | None) -> str | None:
    """The place this home is in, from the address list the resident just picked from. Cache only."""
    if not uprn:
        return None
    return next((a.locality for a in _looked_up(normalise_postcode(postcode)) if a.uprn == uprn), None)


# Royal Mail gives business parks and airports as places too. Nobody says they live in one.
_NOT_HOME = re.compile(r"\b(industrial|business|trading|retail|enterprise|technology|science|commerce|airport)\b", re.IGNORECASE)


def _place(locality: str | None) -> str | None:
    """The address's own place name, which the provider keeps apart from the street and the post town. It's
    never picked out of the written address: Lane End, Park Street and Badger Farm are all places."""
    name = (locality or "").strip()
    return None if not name or _NOT_HOME.search(name) else name[:80]


def _redact(text: str) -> str:
    """Error text without API keys (httpx errors quote the whole URL, key and all)."""
    return re.sub(r"((?:api_)?key=)[^&'\"\s]+", r"\1***", text)


# OS Places turns us away past a number of lookups a minute (50 on the trial, 600 in live use), so we
# count our own and stay under it.
_os_calls: deque = deque()
_os_lock = threading.Lock()


def os_slot(wait: float = 3.0) -> bool:
    """Take one OS lookup from this minute's budget, waiting up to `wait` seconds for one."""
    limit = max(1, getattr(get_settings(), "os_places_per_minute", 45))
    deadline = time.monotonic() + wait
    while True:
        with _os_lock:
            now = time.monotonic()
            while _os_calls and now - _os_calls[0] > 60:
                _os_calls.popleft()
            if len(_os_calls) < limit:
                _os_calls.append(now)
                return True
            free_at = _os_calls[0] + 60
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.25, max(0.0, free_at - time.monotonic())))


ASKED_BY = "api"  # who a lookup is counted against: the worker puts its own name here when it starts


class Refused(ValueError):
    """The address service turned us away: our key, our plan or our balance, not an outage of its own."""


def _answer(r) -> dict:
    """What the service sent back, or what it says is wrong. "429 Too Many Requests" can be this
    minute's limit, the month's, or a plan that's run out, and only the body says which (23 Dec 2026:
    refused from 4:48am, people couldn't finish joining, and nothing here said why)."""
    if r.status_code < 400:
        return r.json()
    try:
        d = r.json()
        d = d.get("fault") or d.get("error") or d
        why = d.get("faultstring") or d.get("message") or ""
    except (ValueError, AttributeError):
        why = getattr(r, "text", "")
    raise (Refused if r.status_code in (401, 402, 403, 429) else ValueError)(f"{r.status_code} {why}".strip())


def address_search_says() -> str:
    """Ask for a postcode everybody knows. Empty when either provider answers, else what they said."""
    errors: list[str] = []
    found = _fetch_addresses(get_settings(), "SW1A 1AA", errors=errors, alert=False)
    return "" if found else "; ".join(errors)


def _fetch_addresses(s, pc: str, errors: list[str] | None = None, alert: bool = True) -> list[AddressHit]:
    from app.services import jobs

    refused = False
    providers = [getattr(s, "address_provider", "none"), getattr(s, "address_fallback", "none")]
    errors = [] if errors is None else errors
    for name in dict.fromkeys(p for p in providers if p and p != "none"):
        fetch = _PROVIDERS.get(name)
        if fetch is None:
            continue
        if name == "os_places" and getattr(s, "os_places_api_key", "") and not os_slot():
            errors.append("os_places: we've used up this minute's lookups")
            refused = True
            continue
        try:
            out = fetch(s, pc)
        except (httpx.HTTPError, ValueError, KeyError) as e:
            said = _redact(str(e) or type(e).__name__)
            for key in (getattr(s, "os_places_api_key", ""), getattr(s, "ideal_postcodes_api_key", "")):
                said = said.replace(key, "***") if key else said  # some quote it back at us
            log.warning("address lookup: %s failed for %s: %s", name, pc, said)
            errors.append(f"{name}: {said[:200]}")
            refused = refused or isinstance(e, Refused)
            continue
        if out:
            jobs.paid_lookup(name, ASKED_BY, pc)
            return out
    # Every provider errored (not "no addresses"): residents have to type it.
    if errors and alert:
        jobs.address_search_failed(pc, errors, refused)
    return []


def _os_places(s, pc: str) -> list[AddressHit] | None:
    if not getattr(s, "os_places_api_key", ""):
        return None
    r = httpx.get(
        "https://api.os.uk/search/places/v1/postcode",
        params={"postcode": pc, "key": s.os_places_api_key, "dataset": "DPA"},
        timeout=10,
    )
    out = []
    for item in _answer(r).get("results", []):
        d = item.get("DPA", {})
        line = d.get("ADDRESS", "")
        out.append(AddressHit(uprn=str(d.get("UPRN")), line=line, house_number=os_door(d),
                              parent_uprn=str(d["PARENT_UPRN"]) if d.get("PARENT_UPRN") else None,
                              locality=_place(d.get("DEPENDENT_LOCALITY"))))
    return out


def _ideal_postcodes(s, pc: str) -> list[AddressHit] | None:
    key = getattr(s, "ideal_postcodes_api_key", "")
    if not key:
        return None
    r = httpx.get(f"https://api.ideal-postcodes.co.uk/v1/postcodes/{pc.replace(' ', '')}",
                  params={"api_key": key}, timeout=10)
    if r.status_code == 404:  # postcode not found: an answer, not an outage
        return []
    out = []
    for a in _answer(r).get("result", []):
        line = ", ".join(x for x in (a.get("line_1"), a.get("line_2"), a.get("line_3"),
                                     a.get("post_town"), a.get("postcode")) if x)
        door = (a.get("building_number") or a.get("building_name")
                or _paon(a.get("line_1", "")))
        out.append(AddressHit(uprn=str(a["uprn"]) if a.get("uprn") else None, line=line,
                              house_number=door or None,
                              locality=_place(a.get("dependant_locality"))))  # their spelling
    return out


_PROVIDERS = {"os_places": _os_places, "ideal_postcodes": _ideal_postcodes}
