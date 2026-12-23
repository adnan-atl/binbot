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


# Postcodes don't move councils and addresses barely change, so cache both. A sign-up asks
# for the same postcode up to three times (council check, address list, start), and the
# address list is a paid OS Places call: cached, a second neighbour or a retry costs nothing.
_TTL = 24 * 3600
_cache: dict[tuple[str, str], tuple[float, object]] = {}


def _cached(kind: str, pc: str, fn):
    hit = _cache.get((kind, pc))
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]
    val = fn()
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


def lookup_addresses(postcode: str, paid_ok: bool = True) -> list[AddressHit]:
    """
    Addresses with UPRNs for a postcode, from ADDRESS_PROVIDER, then ADDRESS_FALLBACK when
    the first errors (outage, rate limit, bad key) or has nothing for the postcode (a new
    build one dataset has and the other doesn't yet):
      os_places        Ordnance Survey Places API (UPRN; free tier)
      ideal_postcodes  Ideal Postcodes (UPRN; pay per lookup, so only as the fallback)
    If both come back empty the sign-up still works: the resident types a house number,
    and councils that need a UPRN go to the neighbours or manual entry.
    """
    s = get_settings()
    pc = normalise_postcode(postcode)
    if s.demo_mode:
        from app.services.demo import demo_addresses

        return demo_addresses(pc)
    if not paid_ok:  # background work (prefetch): the free provider only, never the paid one
        return _cached("addr-free", pc, lambda: _fetch_addresses(s, pc, paid_ok=False, background=True))
    out = _cached("addr", pc, lambda: _fetch_addresses(s, pc))
    if not out:
        _cache.pop(("addr", pc), None)  # don't remember "nothing" (provider down, no key yet)
    return out


def cached_parent_uprn(postcode: str, uprn: str | None) -> str | None:
    """The building a flat belongs to, from the address list the resident just picked from.
    Cache only: never a paid lookup for this."""
    if not uprn:
        return None
    pc = normalise_postcode(postcode)
    for kind in ("addr", "addr-free"):
        hit = _cache.get((kind, pc))
        for a in (hit[1] if hit else None) or []:
            if a.uprn == uprn:
                return a.parent_uprn
    return None


PAID_PROVIDERS = {"ideal_postcodes"}


def _redact(text: str) -> str:
    """Error text without API keys (httpx errors quote the whole URL, key and all)."""
    return re.sub(r"((?:api_)?key=)[^&'\"\s]+", r"\1***", text)


# OS Places allows 50 lookups a minute on our plan, for everything at once (429 beyond that).
# Count them here so sign-ups never queue behind background work: background lookups (the
# neighbour prefetch) only run while the last minute is under half the budget.
_os_calls: deque = deque()
_os_lock = threading.Lock()


def os_slot(background: bool = False, wait: float = 3.0) -> bool:
    """Take one OS lookup from this minute's budget. Sign-ups wait up to `wait` seconds for
    one; background work never waits, it just skips."""
    limit = max(1, getattr(get_settings(), "os_places_per_minute", 45))
    cap = limit // 2 if background else limit
    deadline = time.monotonic() + (0 if background else wait)
    while True:
        with _os_lock:
            now = time.monotonic()
            while _os_calls and now - _os_calls[0] > 60:
                _os_calls.popleft()
            if len(_os_calls) < cap:
                _os_calls.append(now)
                return True
            free_at = _os_calls[0] + 60
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.25, max(0.0, free_at - time.monotonic())))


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


STAY_OFF = 15 * 60  # background lookups leave a service that has turned us away alone this long
_refused_at = float("-inf")


def address_search_says() -> str:
    """Ask for a postcode everybody knows. Empty when either provider answers, else what they said."""
    errors: list[str] = []
    found = _fetch_addresses(get_settings(), "SW1A 1AA", errors=errors, alert=False)
    return "" if found else "; ".join(errors)


def _fetch_addresses(s, pc: str, paid_ok: bool = True, errors: list[str] | None = None,
                     alert: bool = True, background: bool = False) -> list[AddressHit]:
    global _refused_at
    if background and time.monotonic() - _refused_at < STAY_OFF:
        return []
    refused = False
    providers = [getattr(s, "address_provider", "none"), getattr(s, "address_fallback", "none")]
    if not paid_ok:
        providers = [p for p in providers if p not in PAID_PROVIDERS]
    errors = [] if errors is None else errors
    for name in dict.fromkeys(p for p in providers if p and p != "none"):
        fetch = _PROVIDERS.get(name)
        if fetch is None:
            continue
        if name == "os_places" and getattr(s, "os_places_api_key", "") and not os_slot(background):
            if background:
                return []  # busy minute: leave the neighbour for later, sign-ups come first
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
            if isinstance(e, Refused):
                refused, _refused_at = True, time.monotonic()
            continue
        if out:
            return out
    # Every provider errored (not "no addresses"): residents have to type it. A background lookup
    # (filling in a neighbour's calendar) has no resident waiting, so it doesn't page anyone.
    if errors and alert and not background:
        from app.services import jobs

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
                              parent_uprn=str(d["PARENT_UPRN"]) if d.get("PARENT_UPRN") else None))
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
                              house_number=door or None))
    return out


_PROVIDERS = {"os_places": _os_places, "ideal_postcodes": _ideal_postcodes}
