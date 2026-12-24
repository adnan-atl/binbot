"""
Every night: does each council's lookup still work? (Shropshire moved its bin days to a new site in
December 2026, and we found out from a resident who asked for a relative's bins, twice.)

Each council is asked once, for a home we know there or an address its scraper comes with, and what fails is
asked again at the end. One at a time, and only while nobody is using Binjamin: people joining share the
same scraper and its three browsers, and they come first. One that's broken is a job on the board
(services/jobs.py) before anybody meets it.
Nothing here pays for an address search, reaches a resident or changes a date.
"""
import logging
import re
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.base import AdapterError, MissingInput, NoCollectionsForAddress, unreachable
from app.adapters.registry import BLOCKED, CUSTOM, library_input, load_specs
from app.models import ChangeLog, Council, Property, User, UserStatus
from app.services import jobs

log = logging.getLogger(__name__)

CHECKED = "lookup_check"  # ChangeLog kind, a row a council: when it last answered, and since when it hasn't
# Somebody here in the last few minutes may be about to ask for their own bins: wait until they've gone
JUST_HERE = timedelta(minutes=3)
LOOK_AGAIN = 20  # seconds
# Then it's morning, and people are up. Councils it didn't get to are first the next night
LONGEST = timedelta(hours=2)
# A site that's down for a night is having a night off. Two in a row is a job.
A_NIGHT = timedelta(hours=20)
UNTESTED = "lookup:untested"
# Where the library has no address, or one its council doesn't know. Streets, not anybody's home.
SAMPLES = {
    "E06000034": {"postcode": "RM15 4AA", "house_number": "1", "address_line": "Nare Road, Aveley"},
    "E06000051": {"postcode": "SY3 7DD", "house_number": "1", "address_line": "Egland Cottages, Shrewsbury"},
    # Found by its street, but a scraper that says it needs a UPRN isn't asked without one
    "E07000069": {"postcode": "SS7 1TF", "uprn": "1", "house_number": "1", "address_line": "Kiln Road, Benfleet"},
    "E07000047": {"postcode": "PL20 6DT", "uprn": "10001326726", "house_number": "2", "address_line": "Moorland Villas"},
    "W06000020": {"postcode": "NP4 5AA", "uprn": "100100804857", "house_number": "2", "address_line": "Rowan Crescent"},
    "E07000202": {"postcode": "IP3 0AA", "house_number": "1", "address_line": "Siloam Place, Ipswich"},
    "E09000020": {"postcode": "W11 2PS", "house_number": "11", "address_line": "11 Ladbroke Grove, London"},
}


def _home(postcode="", uprn=None, house_number=None, address_line=None, parent_uprn=None) -> SimpleNamespace:
    # With no address line a scraper that needs the street would search for it, and searches cost money
    line = address_line or " ".join(filter(None, [house_number, postcode])) or "-"
    return SimpleNamespace(postcode=postcode or "", uprn=uprn, house_number=house_number, address_line=line,
                           parent_uprn=parent_uprn)


def sample(gss: str, module: str, sample_id: str = "") -> SimpleNamespace | None:
    """An address to ask a council about: ours, or the one the library tests it with."""
    if gss in SAMPLES:
        return _home(**SAMPLES[gss])
    v = library_input().get(module, {})
    asked = {k: x[0] for k, x in parse_qs(urlparse(v.get("url") or "").query).items()}
    uprn = v.get("uprn") or sample_id or (asked.get("uprn") if re.fullmatch(r"\d+", asked.get("uprn", "")) else None)
    house = v.get("house_number") or v.get("paon") or v.get("number")
    if not (uprn or house or v.get("postcode")):
        return None
    return _home(v.get("postcode") or asked.get("p") or "", uprn and str(uprn), house and str(house),
                 v.get("address_line") or asked.get("a"))


def _addresses(db: Session) -> dict[str, list[SimpleNamespace]]:
    """Up to two for each council: a home we serve, then the sample."""
    out: dict[str, list] = {}
    for gss, p in db.execute(select(Council.gss_code, Property).join(Property, Property.council_id == Council.id)
                             .join(User, User.property_id == Property.id)
                             .where(User.status == UserStatus.active, Property.uprn.is_not(None)).order_by(Property.id)):
        out.setdefault(gss, [_home(p.postcode, p.uprn, p.house_number, p.address_line, p.parent_uprn)])
    # A council of our own (registry.CUSTOM) is tested with the library's address for it, when there is one
    for gss, spec in {**CUSTOM, **load_specs()}.items():
        if (s := sample(gss, spec.module, spec.sample_id)) is not None:
            out.setdefault(gss, []).append(s)
    return out


def _ask(council: SimpleNamespace, homes: list[SimpleNamespace]) -> Exception | None:
    """None when it answers for one of them; else what went wrong, the scraper's own trouble first."""
    from app.services.schedule import fetch_collections

    wrong = []
    for home in homes:
        try:
            if fetch_collections(council, home):
                return None
            wrong.append(NoCollectionsForAddress("no collections"))
        except Exception as e:  # whatever it is, it's this council's and mustn't stop the rest
            wrong.append(e if isinstance(e, AdapterError) else AdapterError(f"{type(e).__name__}: {e}"))
            if unreachable(str(e)):
                break
    return min(wrong, key=about_the_address) if wrong else MissingInput("an address to test it with")


def about_the_address(e: Exception) -> bool:
    """The council may be fine and the address wrong."""
    return isinstance(e, (NoCollectionsForAddress, MissingInput)) or "'s list for this postcode" in str(e)


def _somebody_here(db: Session) -> bool:
    here = db.scalar(select(User.id).where(User.last_active_at > datetime.now(timezone.utc) - JUST_HERE).limit(1))
    db.commit()  # nothing held open while the councils take their time
    return here is not None


def wait_for_quiet(db: Session, until: float) -> bool:
    """Once nobody's about. False when the time's up first."""
    while time.monotonic() < until and _somebody_here(db):
        time.sleep(LOOK_AGAIN)
    return time.monotonic() < until


def _while_quiet(db: Session, councils: list[str], until: float) -> Iterator[str]:
    """One council after another, waiting whenever a person is about, until the time's up."""
    for i, gss in enumerate(councils):
        if not wait_for_quiet(db, until):
            log.warning("out of time with %d councils to go: they're first tomorrow", len(councils) - i)
            return
        yield gss


def run(db: Session, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    homes = _addresses(db)
    councils = {g: SimpleNamespace(gss_code=g, name=s.name, adapter=s.module)
                for g, s in {**CUSTOM, **load_specs()}.items() if g not in BLOCKED}
    before = {r.scope_id: r for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == CHECKED))}
    longest_ago = sorted(councils, key=lambda g: before[g].diff.get("asked", "") if g in before else "")
    until = time.monotonic() + LONGEST.total_seconds()
    said, again = {}, []
    for gss in _while_quiet(db, longest_ago, until):
        said[gss] = _ask(councils[gss], homes.get(gss, []))
        if said[gss] is not None and homes.get(gss):
            again.append(gss)
    for gss in _while_quiet(db, again, until):
        said[gss] = _ask(councils[gss], homes[gss])

    out, untested, offline = {"ok": 0, "broken": 0, "down": 0}, [], False
    for gss, error in said.items():
        row = before.get(gss)
        if row is None:
            row = ChangeLog(scope="service", scope_id=gss, kind=CHECKED, diff={})
            db.add(row)
        was = row.diff
        if error is None:
            row.diff = {"ok": now.isoformat(), "asked": now.isoformat()}
            out["ok"] += 1
            _answered(db, gss, now)
            continue
        since = was.get("since") or now.isoformat()
        row.diff = {**was, "since": since, "asked": now.isoformat()}
        if about_the_address(error) and not was.get("ok"):
            untested.append(councils[gss].name)
            continue
        supplier = jobs.supplier_down(councils[gss], str(error))
        offline = offline or supplier
        if unreachable(str(error)) and not supplier and now - datetime.fromisoformat(since) < A_NIGHT:
            out["down"] += 1
            continue
        out["broken"] += 1
        jobs.lookup_failed(db, councils[gss], "", str(error), supplier=supplier)
    db.commit()
    if len(said) == len(councils):  # a night cut short can't say that something's over
        if not offline:
            jobs.settle(db, jobs.GRANICUS, "its councils are answering again")
        _say_untested(db, untested)
    return {**out, "untested": len(untested)}


def _answered(db: Session, gss: str, now: datetime) -> None:
    """Its job comes off, unless it has only just failed for somebody: that may be about their address."""
    for r in jobs.open_jobs(db, "lookup"):
        if r.scope_id == f"lookup:{gss}" and now - datetime.fromisoformat(r.diff["last"]) > jobs.STILL_FAILING:
            jobs.settle(db, r.scope_id, "it answered the nightly check")


def _say_untested(db: Session, names: list[str]) -> None:
    if not names:
        jobs.settle(db, UNTESTED, "there's an address for each of them now")
        return
    jobs.raise_job(db, UNTESTED, "Councils the nightly check can't test", [
        f"{', '.join(sorted(names))}. The address we ask about gives nothing, so we can't say whether these work. "
        "Each needs one its council knows, in SAMPLES (app/services/lookup_check.py)."])
