"""
Stage 1: resolve a property's collection calendar and persist it.

resolve_property()  postcode (+uprn/house) -> Property + Council
refresh_round()     fetch via adapter -> Snapshot -> CollectionEvents (diffed)
schedule_for()      what the UI shows: bins with days/frequency/next date
"""
import re
import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache, partial
from time import monotonic

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.base import (AdapterError, LookupInput, NoCollectionsForAddress, RawCollection,
                               unreachable)
from app.adapters.manual import expand_rule
from app.adapters.registry import BLOCKED, CUSTOM_FIRST, candidates, library_version, spec_for
from app.adapters.ukbcd import UKBCDAdapter
from app.core.config import get_settings
from app.models import (
    BinCategory,
    BinType,
    ChangeLog,
    CollectionEvent,
    Council,
    CouncilStatus,
    Property,
    Snapshot,
    User,
    UserBinSetting,
    now,
)
from app.services import checks as checker
from app.services.holidays import CLOSED, council_moves, has_table, lookup_moves, pages, says_when, sent_to
from app.services.profiles import profile_for
from app.services import geo, sides
from app.services.normalize import (PURPOSE, categorise, colour_of, colours_text, council_category, council_colour, council_purpose,
                                    council_colour_options, describe_rule)

log = logging.getLogger(__name__)


# ------------------------------------------------------------------ councils


def get_or_create_council(db: Session, gss_code: str, name: str) -> Council:
    c = db.scalar(select(Council).where(Council.gss_code == gss_code))
    spec = spec_for(gss_code, name)
    if c is None:
        c = Council(gss_code=gss_code, name=name, country=gss_code[0])
        db.add(c)
        _apply_spec(c, spec)
    elif spec and (c.adapter != spec.module or c.status == CouncilStatus.unsupported):
        # A library upgrade or a registry fix gave this council an adapter: start using it.
        _apply_spec(c, spec)
    db.flush()
    return c


def _apply_spec(c: Council, spec) -> None:
    c.adapter = spec.module if spec else None
    c.adapter_params = {"url": spec.url, "skip_get_url": spec.skip_get_url} if spec else {}
    c.needs_uprn = bool(spec and spec.needs_uprn)
    c.needs_postcode = bool(spec and spec.needs_postcode)
    c.needs_house_number = bool(spec and spec.needs_house_number)
    c.needs_browser = bool(spec and spec.needs_browser)
    c.status = CouncilStatus.ok if spec else CouncilStatus.unsupported
    c.failure_count, c.last_error = 0, None


# A council's holiday note on a bin ("Blue recycling bin (Christmas and New Year)", Rushmoor
# Dec 2026) is the same bin on a moved day, not a new bin: residents only follow the plain one.
_HOLIDAY_NOTE = re.compile(r"\s*[\(\[][^\)\]]*\b(christmas|new year|festive|bank holiday|easter)\b[^\)\]]*[\)\]]\s*$",
                           re.IGNORECASE)
# South Oxfordshire's note was read as part of the name (Dec 2026: "Food bin no garden waste collection due
# to christmas"). Whoever has a bin by that name keeps it, under its own (get_or_create_bin_type).
_NO_GARDEN = re.compile(r"\s+no garden waste collection due to christmas$", re.IGNORECASE)


def plain_label(label: str) -> str:
    return _NO_GARDEN.sub("", _HOLIDAY_NOTE.sub("", label)).strip() or label


# Cheshire East's lookup names the crew's job, and changes it from one day to the next: a home's "Empty
# Standard General Waste" was "Empty Bin Large General Waste" on 23 Dec 2026. That made it a new bin
# nobody had switched on, and the reminder for Wed 30 Dec was dropped.
_SAME_JOB = {"E06000049": (re.compile(r"^Empty (Bin )?(Standard|Large) ", re.IGNORECASE), "Empty Standard ")}


def get_or_create_bin_type(db: Session, council: Council, label: str) -> BinType:
    label = plain_label(label)
    if council.gss_code in _SAME_JOB:
        job, name = _SAME_JOB[council.gss_code]
        label = job.sub(name, label)
    bt = db.scalar(
        select(BinType).where(BinType.council_id == council.id, BinType.council_label == label)
    )
    cat = categorise(label, council.gss_code)
    if bt is None and (bt := next((b for b in db.scalars(select(BinType).where(
            BinType.council_id == council.id, BinType.council_label.istartswith(f"{label} no garden", autoescape=True)))
            if plain_label(b.council_label) == label), None)):
        for st in db.scalars(select(UserBinSetting).where(
                UserBinSetting.bin_type_id == bt.id, UserBinSetting.label == bt.council_label)):
            st.label = label
        bt.council_label, bt.colour = label, colour_of(label)
    if bt:
        learned = bt.category == BinCategory.other and cat != BinCategory.other
        # The council's own meaning for a colour beats our earlier guess from the label
        # (Lambeth's "brown bin" is food waste; the general rules read it as garden).
        if bt.category != cat and (learned or council_category(label, council.gss_code)):
            for st in db.scalars(select(UserBinSetting).where(
                    UserBinSetting.bin_type_id == bt.id, UserBinSetting.category == bt.category)):
                st.category = cat
            bt.category = cat
        return bt
    bt = BinType(council_id=council.id, council_label=label,
                 category=cat, colour=colour_of(label))
    db.add(bt)
    db.flush()
    return bt


# ------------------------------------------------------------------ properties


def resolve_property(
    db: Session, postcode: str, uprn: str | None = None, house_number: str | None = None,
    address_line: str | None = None,
) -> Property:
    info = geo.lookup_postcode(postcode)
    council = get_or_create_council(db, info.gss_code, info.district)
    prop = None
    if uprn:
        prop = db.scalar(select(Property).where(Property.uprn == uprn))
    if prop is None and house_number:
        prop = db.scalar(
            select(Property).where(Property.postcode == info.postcode,
                                   Property.house_number == house_number, Property.uprn.is_(None))
        )
    if prop is None:
        prop = Property(uprn=uprn, postcode=info.postcode, house_number=house_number,
                        address_line=address_line, council_id=council.id,
                        lat=info.lat, lng=info.lng,
                        round_key=round_key_for(db, council, info.postcode, house_number, uprn))
        db.add(prop)
        db.flush()
    if prop.uprn and not prop.parent_uprn:
        prop.parent_uprn = geo.cached_parent_uprn(info.postcode, prop.uprn)
    if prop.uprn and not prop.locality:
        prop.locality = geo.cached_locality(info.postcode, prop.uprn)
    return prop


def exact_home(db: Session, prop: Property) -> Property:
    """Somebody typed their house in because the address search was down, or hadn't their street yet,
    and their council can't find it from that. Their exact address, if the search has it now. When
    somebody else has joined from that home since, theirs is the record to use."""
    if prop.uprn or not prop.house_number:
        return prop
    home = geo.find_home(prop.house_number, geo.lookup_addresses(prop.postcode))
    if home is None:
        return prop
    known = db.scalar(select(Property).where(Property.uprn == home.uprn))
    if known is not None:
        return known
    prop.uprn, prop.parent_uprn = home.uprn, home.parent_uprn
    prop.house_number, prop.address_line, prop.locality = home.house_number, home.line, home.locality
    return prop


def postcode_round_key(council: Council, postcode: str) -> str:
    """
    Default round: everyone on a postcode shares one calendar. A UK postcode is one
    side of one street (15-40 homes) and the lorry drives streets, not houses, so the
    first neighbour's lookup serves the whole postcode. Paid address lookups happen once
    per postcode, not once per user. A home whose dates differ gets its own round via
    own_round().
    """
    return f"pc:{council.gss_code}:{postcode}"


def round_key_for(db: Session, council: Council, postcode: str, house_number: str | None,
                  uprn: str | None) -> str:
    """The postcode round, or this home's side of it when the postcode is split (sides.py).
    A home whose side we can't tell joins the base round: it's where the calendar began."""
    base = postcode_round_key(council, postcode)
    return sides.side_key(db, base, house_number, uprn, postcode) or base


def own_round(db: Session, prop: Property) -> None:
    """Detach a property from its postcode round (its dates differ from the neighbours')."""
    prop.round_key = f"p:{prop.id}"
    db.flush()


def round_has_calendar(db: Session, round_key: str) -> bool:
    return db.scalar(
        select(CollectionEvent.id).where(CollectionEvent.round_key == round_key,
                                         CollectionEvent.date >= date.today()).limit(1)
    ) is not None


def lapsed_bins(db: Session, round_key: str, today: date | None = None) -> dict[str, date]:
    """Bins whose dates ran out since we last asked the council: {bin_type_id: last date}.
    Councils that publish only "your next collection" leave a stored calendar with nothing
    upcoming for a bin once that day passes, so reusing it as it is would lose the bin. A bin
    that already had no dates left when we last asked (garden waste in winter) doesn't count:
    asking again wouldn't bring it back."""
    today = today or date.today()
    asked = db.scalar(select(func.max(Snapshot.fetched_at))
                      .where(Snapshot.round_key == round_key, Snapshot.ok.is_(True)))
    asked_on = asked.date() if asked else None
    last = db.execute(select(CollectionEvent.bin_type_id, func.max(CollectionEvent.date))
                      .where(CollectionEvent.round_key == round_key)
                      .group_by(CollectionEvent.bin_type_id)).all()
    return {bt: d for bt, d in last if d < today and (asked_on is None or d >= asked_on)}


def round_is_current(db: Session, round_key: str) -> bool:
    """A stored calendar a new neighbour can be given without asking the council again."""
    return round_has_calendar(db, round_key) and not lapsed_bins(db, round_key)


def representative_for(db: Session, round_key: str) -> Property | None:
    """The property to fetch a round with: prefer one with a UPRN, then one with a house
    number (some councils look up by number + postcode), then the oldest."""
    return db.scalar(
        select(Property).where(Property.round_key == round_key)
        .order_by(Property.uprn.is_(None), Property.house_number.is_(None), Property.created_at)
    )


# ------------------------------------------------------------------ a resident's pattern on a council bin

_DAY_NUM = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def usual_days(dates) -> set[int]:
    """The weekday(s) a bin normally goes out on: the ones that come up again and again, so a
    collection that moved doesn't count as another bin day. Too little to go on: all of them."""
    n = Counter(d.weekday() for d in set(dates))
    often = {day for day, times in n.items() if times > 1 and times * 2 > max(n.values())}
    return often or set(n)


def moved_dates(dates) -> dict[date, date]:
    """{usual date: when it went out instead} for one bin, read off its own calendar: Hounslow's
    Wednesday bins had Tue 22 Dec where Wed 23 should be. Paired in order, because over Christmas a
    round can slip more than half way to its next one (Windsor: Thu 31 Dec went on Tue 5 Jan, Thu 7
    on Mon 11). Nothing when the pattern isn't clear."""
    ds = sorted(set(dates))
    days = usual_days(ds)
    off = [d for d in ds if d.weekday() not in days]
    if not off:
        return {}
    by_day = [[d for d in ds if d.weekday() == day] for day in days]
    if any(len(on) < 2 for on in by_day):
        return {}
    # How often: between one date and the next, to the nearest week; for a bin that goes out twice a
    # week, between one Tuesday and the next.
    runs = [ds] if len(days) == 1 else by_day
    gaps = Counter(round((b - a).days / 7) * 7 for run in runs for a, b in zip(run, run[1:]))
    gaps.pop(0, None)
    step = min(gaps, key=lambda g: (-gaps[g], g), default=0)
    if not 7 <= step <= 28:
        return {}
    expected: set[date] = set()
    for on in by_day:
        d = on[0]
        while d - timedelta(days=step) >= ds[0] - timedelta(days=6):
            d -= timedelta(days=step)
        while d <= ds[-1] + timedelta(days=6):
            expected.add(d)
            d += timedelta(days=step)
    missing = sorted(expected - set(ds))

    @lru_cache(maxsize=None)
    def best(i: int, j: int) -> tuple[int, tuple]:
        if j == len(off):
            return sum(7 for m in missing[i:] if ds[0] < m < ds[-1]), ()
        if i == len(missing):
            return 14 * (len(off) - j), ()
        cost, pairs = best(i, j + 1)
        options = [(cost + 14, pairs)]  # a date we can't explain
        cost, pairs = best(i + 1, j)
        options.append((cost + (7 if ds[0] < missing[i] < ds[-1] else 0), pairs))  # one that was skipped
        if abs((off[j] - missing[i]).days) <= 6:
            cost, pairs = best(i + 1, j + 1)
            options.append((cost + abs((off[j] - missing[i]).days), ((missing[i], off[j]), *pairs)))
        return min(options, key=lambda o: o[0])

    return dict(best(0, 0)[1])


def moves_shown(db: Session, round_key: str, category: str,
                today: date | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """What the council's own calendar for this home has moved, as {usual date: new date}: for its
    other bins, then for this kind of bin. Only a date every bin agrees on (some councils move
    each colour to a different day). Dates we projected ourselves aren't evidence."""
    today = today or date.today()
    by_bin: dict[tuple[str, str], set[date]] = {}
    for bt_id, cat, d in db.execute(
            select(BinType.id, BinType.category, CollectionEvent.date)
            .join(BinType, BinType.id == CollectionEvent.bin_type_id)
            .outerjoin(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
            .where(CollectionEvent.round_key == round_key,
                   CollectionEvent.date >= today - timedelta(days=70),
                   (Snapshot.id.is_(None)) | (Snapshot.source != "projected"))):
        by_bin.setdefault((bt_id, getattr(cat, "value", cat)), set()).add(d)
    mine: dict[date, set[date]] = {}
    theirs: dict[date, set[date]] = {}
    for (_, cat), dates in by_bin.items():
        for usual, new in moved_dates(dates).items():
            (mine if cat == category else theirs).setdefault(usual, set()).add(new)
    return tuple({usual.isoformat(): new.isoformat() for usual, news in found.items() if len(news) == 1
                  for new in news} for found in (theirs, mine))


def moves_for(db: Session, prop: Property, s: UserBinSetting, today: date) -> dict[str, str | None]:
    """{usual date: new date, None for no collection} for a bin whose day the resident gave us."""
    rule, cat = s.override_rule or {}, s.category.value
    gss = prop.council.gss_code if prop.council else None
    others, own = moves_shown(db, prop.round_key, cat, today)
    page = council_moves(gss, cat, often=len(rule.get("days") or []) > 1)
    return {**({} if has_table(gss) else others), **page, **own, **(rule.get("moves") or {})}


def resident_dates(db: Session, prop: Property | None, s: UserBinSetting, today: date | None = None,
                   horizon: int = 60) -> list[date]:
    """
    The dates for a bin whose day the resident gave us (override_rule), moved the way Christmas
    moves the rest of their bins: what the council's Christmas page says for this kind of bin
    (holidays.py), or without a page what its calendar shows for the home's other bins; then what
    its calendar shows for this kind of bin, then any date they moved themselves. Later wins.
    22 Dec 2026, Hounslow: the council's bins went a day early and two recycling boxes the
    resident had added stayed on the Wednesday, so they were reminded twice.
    """
    today = today or date.today()
    rule = s.override_rule or {}
    if prop is None:
        return expand_rule(rule, today, horizon)
    dates = expand_rule({**rule, "moves": moves_for(db, prop, s, today)}, today, horizon)
    if s.bin_type_id:
        dates = with_council_dates(db, prop.round_key, s.bin_type_id, rule, dates, today)
    return dates


def usual_for(gss: str | None, category: str, d: date) -> set[date]:
    """The usual days a council's date can stand for: itself, and any its Christmas page moves there.
    Tue 19 Jan in Windsor is a Monday round, a day late. Garden waste often goes with the rest once it's
    back, whatever the page says about its pause, so both are possible."""
    found = {d}
    for kind in {category, BinCategory.general.value}:
        found |= {date.fromisoformat(u) for u, to in council_moves(gss, kind).items() if to == d.isoformat()}
    return found


def week_of(gss: str | None, category: str, dates, days=(), today: date | None = None) -> date | None:
    """The Monday of a week this bin goes out in, read off the council's own dates: which week a
    fortnightly bin is on. days: what the resident calls its day. None when the dates don't say, and
    then it isn't for us to guess. 23 Dec 2026, Windsor: the council's only garden date was four weeks
    off, further than the site offers, so nobody was asked and we made it the wrong week."""
    today = today or date.today()
    stands_for = {d: usual_for(gss, category, d) for d in dates}
    usual = {_DAY_NUM[d] for d in days if d in _DAY_NUM} or usual_days([u for us in stands_for.values() for u in us])
    for d in [*sorted(d for d in stands_for if d >= today), *sorted((d for d in stands_for if d < today), reverse=True)]:
        us = {u for u in stands_for[d] if u.weekday() in usual} or stands_for[d]
        mondays = {u - timedelta(days=u.weekday()) for u in us}
        if len(mondays) == 1:
            return mondays.pop()
    return None


def bin_week(db: Session, prop: Property | None, bin_type_id: str | None, category: str, days=(),
             today: date | None = None) -> str | None:
    """week_of for a council bin of this home, as the "anchor" of a resident's rule."""
    if prop is None or not bin_type_id:
        return None
    today = today or date.today()
    dates = db.scalars(select(CollectionEvent.date).where(
        CollectionEvent.round_key == prop.round_key, CollectionEvent.bin_type_id == bin_type_id,
        CollectionEvent.date >= today - timedelta(days=70))).all()
    monday = week_of(prop.council.gss_code if prop.council else None, category, dates, days, today)
    return monday.isoformat() if monday else None


def follows_council_days(db: Session, round_key: str, bin_type_id: str, rule: dict,
                         today: date | None = None) -> bool:
    """Did the resident keep the council's day for this bin and only say how often it goes out?
    (Councils that publish just the next date leave the frequency to them.) A resident who
    picked a different day has told us the council is wrong for their home: their day stands."""
    today = today or date.today()
    mine = {_DAY_NUM[d] for d in rule.get("days", []) if d in _DAY_NUM}
    dates = db.scalars(select(CollectionEvent.date).where(
        CollectionEvent.round_key == round_key, CollectionEvent.bin_type_id == bin_type_id,
        CollectionEvent.date >= today - timedelta(days=70))).all()
    bt = db.get(BinType, bin_type_id)
    if bt is not None and bt.council is not None:  # a day moved over Christmas isn't the bin's own day
        dates = [u for d in dates for u in usual_for(bt.council.gss_code, bt.category.value, d)]
    council = usual_days(dates)
    return bool(mine) and bool(council) and mine <= council


def with_council_dates(db: Session, round_key: str, bin_type_id: str, rule: dict,
                       dates: list[date], today: date | None = None) -> list[date]:
    """
    A resident's pattern on a council bin, corrected by the dates the council actually
    publishes. Their pattern fills in what the council doesn't say (how often); where the
    council gives a date that isn't on the pattern, the council's date replaces the nearest
    pattern date within a week (a bank holiday move), so Christmas changes still reach them.
    Left alone: a bin whose day the resident changed, and any date they moved themselves.
    """
    today = today or date.today()
    if not follows_council_days(db, round_key, bin_type_id, rule, today):
        return dates
    council = sorted(set(db.scalars(select(CollectionEvent.date).where(
        CollectionEvent.round_key == round_key, CollectionEvent.bin_type_id == bin_type_id,
        CollectionEvent.date >= today)).all()))
    moves = rule.get("moves") or {}
    theirs = {date.fromisoformat(v) for v in moves.values() if v}
    out = set(dates)
    for d in council:
        if d in out or d.isoformat() in moves:
            continue
        near = sorted((abs((r - d).days), r) for r in out
                      if abs((r - d).days) <= 6 and r not in council and r not in theirs)
        if near:
            out.discard(near[0][1])
        out.add(d)
    return sorted(out)


# ------------------------------------------------------------------ fetching


def _adapter_for(council: Council):
    adapters = _adapters_for(council)
    return adapters[0] if adapters else None


def _adapters_for(council: Council) -> list[UKBCDAdapter]:
    if not council.adapter:
        return []
    return [UKBCDAdapter(spec) for spec in candidates(council.gss_code, council.name)]


NO_LOOKUP = "no adapter for council"


def fetch_collections(council: Council, prop: Property) -> list[RawCollection]:
    """
    The council's calendar for this home. Fallbacks, in order, before giving up:
      1. every scraper that serves the council (ours, the library's, older modules)
      2. for each, the home's full details, then postcode + house number only (some
         scrapers misname their inputs: Westminster's "uprn" is a street id)
    After this, sign-up still has the neighbours (verify.rescue_round) and a round that
    had a calendar keeps its pattern going (project_round).
    """
    s = get_settings()
    if s.demo_mode:
        from app.services.demo import demo_collections

        return demo_collections()
    if getattr(council, "gss_code", None) in BLOCKED:
        raise AdapterError("council blocks automated lookups", retryable=False)
    adapters = _adapters_for(council)
    if not adapters:
        raise AdapterError(NO_LOOKUP, retryable=False)
    full = LookupInput(postcode=prop.postcode, uprn=prop.uprn, house_number=prop.house_number,
                       parent_uprn=getattr(prop, "parent_uprn", None),
                       address_line=getattr(prop, "address_line", None))
    if getattr(council, "gss_code", None) in CUSTOM_FIRST and len(adapters) > 1:
        return lookup_moves(council.gss_code, _still_to_come(_hedged(adapters[0], adapters[1], full)))
    first: AdapterError | None = None
    for adapter in adapters:
        try:
            return lookup_moves(getattr(council, "gss_code", None), _still_to_come(_fetch_one(adapter, full)))
        except AdapterError as e:
            first = first or e
            log.info("fetch: %s failed for %s: %s", adapter.name, prop.postcode, e)
            if unreachable(str(e)):
                break  # the council's site isn't answering: another scraper hits the same site
    raise first


LONG_GONE = timedelta(days=7)


def _still_to_come(items: list[RawCollection]) -> list[RawCollection]:
    """A lookup that only knows days gone by has stopped working, however well it answers: people in
    Edinburgh and Epping Forest got no days and nobody heard (Dec 2026: one's dates were worked out up
    to that November, the other's map was two years old). A few days old is only a council that hasn't
    put the next one up yet."""
    last = max((i.date for i in items), default=None)
    if last is not None and last < date.today() - LONG_GONE:
        raise AdapterError(f"its dates have all passed, the last one was {last:%-d %b %Y}", retryable=False)
    return items


HEDGE_AFTER_SECONDS = 8


def _hedged(fast: UKBCDAdapter, backup: UKBCDAdapter, full: LookupInput) -> list[RawCollection]:
    """Our quick scraper first; if it hasn't answered within HEDGE_AFTER_SECONDS (or fails),
    start the library's browser scraper too, and take whichever comes back first with dates.
    One result is recorded, whichever wins; the other is ignored. Racing both from the start
    would tie up a browser session (~27s) on every lookup for the rare case the quick one is
    slow, so the browser only starts when it's needed."""
    import concurrent.futures as cf

    ex = cf.ThreadPoolExecutor(max_workers=2)
    try:
        running = {ex.submit(_fetch_one, fast, full): fast}
        done, _ = cf.wait(running, timeout=HEDGE_AFTER_SECONDS)
        errors: list[AdapterError] = []
        for f in done:
            try:
                return f.result()
            except AdapterError as e:
                errors.append(e)
                if isinstance(e, NoCollectionsForAddress) or unreachable(str(e)):
                    raise  # the council answered "nothing here", or isn't answering at all
        running[ex.submit(_fetch_one, backup, full)] = backup
        pending = {f for f in running if not f.done()}
        while pending:
            done, pending = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for f in done:
                try:
                    items = f.result()
                    if running[f] is backup:
                        log.info("fetch: %s was slow or failed; %s answered", fast.name, backup.name)
                    return items
                except AdapterError as e:
                    errors.append(e)
                    log.info("fetch: %s failed for %s: %s", running[f].name, full.postcode, e)
        raise errors[0]
    finally:
        ex.shutdown(wait=False)  # a slower loser finishes on its own; its result is dropped


def _fetch_one(adapter: UKBCDAdapter, full: LookupInput) -> list[RawCollection]:
    try:
        return adapter.fetch(full)
    except AdapterError as first:
        if not full.uprn or adapter.spec.needs_uprn and not adapter.spec.needs_postcode \
                or unreachable(str(first)):
            raise
        try:
            return adapter.fetch(LookupInput(postcode=full.postcode, uprn=None,
                                             house_number=full.house_number,
                                             address_line=full.address_line), validate=False)
        except AdapterError:
            raise first


# Sources whose events aren't this address's own scrape: a refresh that doesn't list them
# isn't a removal, and one that does list them adopts them.
BORROWED_SOURCES = ("neighbours", "projected")
PROJECT_AHEAD = timedelta(days=28)


def counts_from(dates: set[date], moves: dict[date, date | None], says, shows, was: date | None) -> date | None:
    """The usual day behind a bin's last date, to count the next ones on from. None when we can't tell,
    and then nothing is carried on: another look at the council beats a guess.

    Its own dates say, when there are enough (Brighton, Dec 2026: Mon 21 Dec was a Tuesday bin brought
    forward, and every date after it came out a day early). When Christmas is all we have, the page
    says: Cotswold's Friday bins came forward to Thu 24 Dec, two new homes had only that date, and
    counting from the Thursday put New Year's bins on Thu 31 Dec. They go out on Sat 2 Jan.

    moves: what the council's page moves. says(day): whether we know what happens to a bin due then.
    shows(): whether the council's lookup has its Christmas changes in. was: the usual day we've noted."""
    last = max(dates)
    for usual, new in moved_dates(dates).items():
        if new == last:
            return usual
    calm = {d.weekday() for d in dates if says(d) and d not in moves and d not in moves.values()}
    could = [last, *(usual for usual, to in moves.items() if to == last)]
    if calm:
        return next((d for d in could if d.weekday() in calm), None)
    if was in could[1:]:
        return was
    if not says(last) or len(could) > 1 and last.weekday() >= 5 or last in moves and shows():
        could.remove(last)
    return could[0] if len(could) == 1 else None


def project_round(db: Session, prop: Property, today: date | None = None, until: date | None = None) -> int:
    """
    Last fallback, for a round that had a calendar: the council's site is down (or its
    scraper broke) and the known dates are running out. Carry each bin's own pattern
    forward a few weeks, so reminders don't just stop. Only bins whose interval is backed
    by at least two gaps (checks.observe); never invents a bin. The next good scrape
    replaces these dates (BORROWED_SOURCES), and ops see a "projected" row.

    It stops at the first day nobody can vouch for (holidays.says_when) instead of stepping over it: a
    round with dates further on isn't asked about again, and the gap would go unnoticed.
    """
    from app.services.xmas_lists import shows_its_moves

    today = today or date.today()
    horizon = max(today + PROJECT_AHEAD, until or today)
    council, gss = prop.council, prop.council.gss_code if prop.council else None
    events = db.scalars(select(CollectionEvent).where(
        CollectionEvent.round_key == prop.round_key,
        CollectionEvent.date >= today - timedelta(days=120))).all()
    by_bin: dict[str, dict[date, date | None]] = {}
    for e in events:
        by_bin.setdefault(e.bin_type_id, {})[e.date] = e.moved_from
    planned: list[tuple[str, date, date | None]] = []  # bin, date, the usual date if it moved
    prof = profile_for(gss, today)
    policy = {s.category: s.every_days for s in (prof.streams if prof else ()) if s.every_days}
    for bt_id, was in by_bin.items():
        dates = set(was)
        interval = _project_interval(db, prop, bt_id, dates, policy)
        if not interval:
            continue
        says, moves = _page_on(db, gss, bt_id)
        d = counts_from(dates, moves, says, lambda: shows_its_moves(db, council), was[max(dates)])
        while d and (d := d + timedelta(days=interval)) <= horizon:
            if d >= today and not says(d):
                break
            to = moves.get(d, d)  # None: the council isn't collecting it
            if to and to >= today and to not in dates:
                planned.append((bt_id, to, d if to != d else None))
                dates.add(to)
    if not planned:
        return 0
    snap = Snapshot(round_key=prop.round_key, council_id=prop.council_id, source="projected",
                    adapter_version=library_version(), content_hash="", raw={
                        "bins": [{"bin_type_id": b, "collectionDate": d.isoformat()} for b, d, _ in planned]})
    db.add(snap)
    db.flush()
    for bt_id, d, usual in planned:
        db.add(CollectionEvent(round_key=prop.round_key, bin_type_id=bt_id, date=d,
                               snapshot_id=snap.id, moved_from=usual))
    db.add(ChangeLog(scope="round", scope_id=prop.round_key, kind="projected",
                     diff={"events": len(planned), "until": horizon.isoformat()}))
    db.flush()
    return len(planned)


def _page_on(db: Session, gss: str | None, bt_id: str):
    """What the council's Christmas page has to say about one bin: whether it says what happens to a
    given usual day, and the days it moves."""
    bt = db.get(BinType, bt_id)
    label, kind = (bt.council_label, getattr(bt.category, "value", bt.category)) if bt else ("", "")
    says = partial(says_when, gss, label, kind)
    found = pages(gss)
    moves = council_moves(gss, found[0].kind(label, kind) if len(found) == 1 else kind)
    return says, {u: to and date.fromisoformat(to) for day, to in moves.items() if says(u := date.fromisoformat(day))}


def _project_interval(db: Session, prop: Property, bt_id: str, dates: set[date],
                      policy: dict[str, int]) -> int | None:
    """How often to carry a bin forward, most trusted first: its own dates (two gaps or more),
    the council's stated policy for that kind of bin, the same bin on the council's other
    rounds, then its own single gap. A new resident's round has only a week or two of dates,
    and those are exactly the rounds that went quiet in Nov 2026 when councils stopped
    answering. A bin with one date and nothing else to go on isn't guessed: the watchdog
    reports the round instead."""
    interval, evidence = checker.observe(sorted(dates))
    if interval and evidence >= 2:
        return interval
    bt = db.get(BinType, bt_id)
    cat = getattr(bt.category, "value", bt.category) if bt else None
    if cat in policy:
        return policy[cat]
    learned = learned_interval(db, bt_id, exclude_round=prop.round_key)
    return learned or interval


def _hash(items: list[RawCollection]) -> str:
    payload = sorted((i.label, i.date.isoformat()) for i in items)
    return hashlib.sha256(json.dumps(payload).encode()).hexdigest()


@dataclass
class RefreshResult:
    snapshot: Snapshot | None
    changed: bool
    diff: dict
    error: str | None = None


# Bins only some homes on a postcode have (a garden subscription, a different size of refuse
# bin) aren't in the answer for a home without them. Ask up to this many of the round's other
# homes for those bins; a resident waiting at sign-up gets fewer, and none after a slow lookup.
COVER_HOMES, COVER_HOMES_WAITING, COVER_AFTER_SECONDS = 4, 2, 5.0
# A bin with dates this recent still counts as one the round has.
RECENT_BIN = timedelta(days=35)


def _in_window(items: list[RawCollection], today: date) -> list[RawCollection]:
    """Keep a bounded horizon; drop past dates."""
    horizon = today + timedelta(days=get_settings().horizon_days)
    return [i for i in items if today <= i.date <= horizon]


def _cover_other_homes(db: Session, prop: Property, items: list[RawCollection], today: date,
                       homes: int) -> tuple[list[RawCollection], set[str]]:
    """
    The round has bins this address's answer doesn't mention: ask the round's other homes
    for them. Returns (their dates for those bins, bins still unaccounted for). A bin stays
    unaccounted for when we couldn't ask every other home, so its absence proves nothing and
    its dates are left alone; when every other home answered without it, it has really gone.
    """
    council = prop.council
    listed = {get_or_create_bin_type(db, council, i.label).id for i in items}
    known = set(db.scalars(select(CollectionEvent.bin_type_id).where(
        CollectionEvent.round_key == prop.round_key, CollectionEvent.date >= today - RECENT_BIN)).all())
    missing = known - listed
    if not missing:
        return [], set()
    others = db.scalars(
        select(Property).where(Property.round_key == prop.round_key, Property.id != prop.id,
                               Property.id.in_(select(User.property_id)))
        .order_by(Property.created_at).limit(homes + 1)).all()
    asked_all = len(others) <= homes
    extra: dict[tuple[str, date], RawCollection] = {}
    found: set[str] = set()
    for other in others[:homes]:
        if found >= missing:
            break
        try:
            got = _in_window(fetch_collections(council, other), today)
        except AdapterError as e:
            log.info("refresh: other home on %s failed: %s", prop.round_key, e)
            asked_all = False
            continue
        for i in got:
            bt_id = get_or_create_bin_type(db, council, i.label).id
            if bt_id in missing:
                extra[(i.label, i.date)] = i
                found.add(bt_id)
    return list(extra.values()), (missing - found if not asked_all else set())


# A neighbour's calendar has the street's days, but which bins a home has is its own (a garden
# subscription, a 120 litre bin where next door has 180). When the council answers quickly,
# ask it about this home too; give up after the deadline and use the street's bins.
QUICK_LOOKUP_SECONDS = 5.0
OWN_BINS_DEADLINE = 13.0


def council_is_quick(db: Session, council: Council) -> bool:
    """Has this council answered a sign-up's lookup within QUICK_LOOKUP_SECONDS before?"""
    best = db.scalar(select(func.min(User.lookup_seconds))
                     .join(Property, Property.id == User.property_id)
                     .where(Property.council_id == council.id,
                            User.lookup_source.in_(("council", "demo"))))
    return best is not None and best <= QUICK_LOOKUP_SECONDS


def own_bins(db: Session, prop: Property, today: date | None = None) -> set[str] | None:
    """
    The bins the council lists for this home, as bin type ids, for a home joining a round
    that already has a calendar. A bin the round didn't have yet is added with its dates;
    nothing else on the round changes (one home's answer says nothing about the neighbours').
    None when the council didn't answer in time, had nothing, or disagrees with the round's
    days, so the caller falls back to every bin on the round.
    """
    import concurrent.futures as cf
    from types import SimpleNamespace

    today = today or date.today()
    council = prop.council
    # Plain copies: the lookup runs on another thread, which mustn't touch the session.
    c = SimpleNamespace(adapter=council.adapter, gss_code=council.gss_code, name=council.name,
                        adapter_params=council.adapter_params)
    home = SimpleNamespace(postcode=prop.postcode, uprn=prop.uprn, house_number=prop.house_number,
                           address_line=prop.address_line, round_key=prop.round_key)
    ex = cf.ThreadPoolExecutor(max_workers=1)
    try:
        items = ex.submit(fetch_collections, c, home).result(timeout=OWN_BINS_DEADLINE)
    except cf.TimeoutError:
        log.info("own bins: %s took over %ss for %s", council.name, OWN_BINS_DEADLINE, prop.postcode)
        return None
    except Exception as e:  # the street's calendar still stands
        log.info("own bins: %s failed for %s: %s", council.name, prop.postcode, e)
        return None
    finally:
        ex.shutdown(wait=False)
    items = _in_window(items, today)
    if not items:
        return None
    round_days: dict[str, set[int]] = {}
    for e in db.scalars(select(CollectionEvent).where(
            CollectionEvent.round_key == prop.round_key, CollectionEvent.date >= today)):
        round_days.setdefault(e.bin_type_id, set()).add(e.date.weekday())
    theirs = [(get_or_create_bin_type(db, council, i.label).id, i.date) for i in items]
    # A bin the street has, on a day the street doesn't put it out: this home may be on
    # another round (a split postcode). That's for verify.py and split.py to settle with
    # more than one answer; change nothing here.
    if any(bt in round_days and d.weekday() not in round_days[bt] for bt, d in theirs):
        log.info("own bins: %s differs from its round's days, left to verify", prop.postcode)
        return None
    mine = {bt for bt, _ in theirs}
    for bt, d in theirs:
        if bt not in round_days:  # a bin nobody on the round had yet: its dates come with it
            db.add(CollectionEvent(round_key=prop.round_key, bin_type_id=bt, date=d))
    db.flush()
    return mine


def refresh_round(db: Session, prop: Property, source: str = "council",
                  waiting: bool = False) -> RefreshResult:
    """Fetch the calendar for a property's round, store it, and diff against what we had.
    `waiting`: a resident is watching the loader, so keep the extra lookups short."""
    council = prop.council
    s = get_settings()
    today = date.today()
    started = monotonic()
    try:
        items = fetch_collections(council, prop)
    except AdapterError as e:
        snap = Snapshot(round_key=prop.round_key, council_id=council.id, source=source,
                        adapter_version=library_version(), content_hash="", raw={},
                        ok=False, error=str(e))
        db.add(snap)
        if not isinstance(e, NoCollectionsForAddress):
            _mark_failure(db, council, str(e), retryable=e.retryable)
            _keep_going(db, prop)
        db.commit()
        return RefreshResult(snapshot=snap, changed=False, diff={}, error=str(e))

    if any(i.usual and i.usual.isoformat() in CLOSED for i in items):
        remember_left_out(db, prop.round_key)
    items = _in_window(items, today)
    homes = COVER_HOMES
    if waiting:
        homes = COVER_HOMES_WAITING if monotonic() - started < COVER_AFTER_SECONDS else 0
    extra, keep = _cover_other_homes(db, prop, items, today, homes)
    items = items + extra
    content_hash = _hash(items)
    last = db.scalar(
        select(Snapshot).where(Snapshot.round_key == prop.round_key, Snapshot.ok.is_(True))
        .order_by(Snapshot.fetched_at.desc())
    )
    snap = Snapshot(round_key=prop.round_key, council_id=council.id, source=source,
                    adapter_version=library_version(), content_hash=content_hash,
                    raw={"bins": [{"type": i.label, "collectionDate": i.date.isoformat()}
                                  for i in items]})
    db.add(snap)
    db.flush()
    _mark_success(council)

    if last and last.content_hash == content_hash:
        db.commit()
        return RefreshResult(snapshot=snap, changed=False, diff={})

    diff = _apply_events(db, prop.round_key, council, items, snap, keep)
    if last is not None and any(diff.values()):
        db.add(ChangeLog(scope="round", scope_id=prop.round_key, kind="dates_changed", diff=diff))
    db.commit()
    return RefreshResult(snapshot=snap, changed=last is not None, diff=diff)


def last_regular_dates(db: Session, keys) -> dict[str, date]:
    """Each round's last date for a bin it collects regularly. A bin with one date on the
    round (Richmond's Christmas tree collection on 4 Jan) is a one-off and doesn't count:
    it made a round whose site lists only the next collection look covered for a month,
    so nothing was re-asked or projected (Dec 2026)."""
    rows = db.execute(
        select(CollectionEvent.round_key, CollectionEvent.bin_type_id,
               func.max(CollectionEvent.date), func.count(func.distinct(CollectionEvent.date)))
        .where(CollectionEvent.round_key.in_(list(keys)))
        .group_by(CollectionEvent.round_key, CollectionEvent.bin_type_id)).all()
    regular: dict[str, date] = {}
    any_: dict[str, date] = {}
    for key, _bt, last, n in rows:
        any_[key] = max(any_.get(key, date.min), last)
        if n >= 2:
            regular[key] = max(regular.get(key, date.min), last)
    return {k: regular.get(k, v) for k, v in any_.items()}


def _keep_going(db: Session, prop: Property) -> None:
    """A refresh failed. If this round's known dates run out within PROJECT_AHEAD, extend
    them from the pattern (project_round) so reminders carry on while the council's down."""
    last = last_regular_dates(db, [prop.round_key]).get(prop.round_key)
    if last is not None and last < date.today() + PROJECT_AHEAD:
        project_round(db, prop)


LEFT_OUT = "left_christmas_out"


def remember_left_out(db: Session, round_key: str, moved: list[dict] | None = None) -> None:
    """This round's lookup still had a bin on Christmas Day. By January nothing it gives shows that
    any more, and Fri 8 Jan needs moving just the same (put_right.py)."""
    if moved or db.scalar(select(ChangeLog.id).where(ChangeLog.kind == LEFT_OUT, ChangeLog.scope_id == round_key).limit(1)) is None:
        db.add(ChangeLog(scope="round", scope_id=round_key, kind=LEFT_OUT, diff={"moved": moved or []}))


def _apply_events(db: Session, round_key: str, council: Council, items: list[RawCollection],
                  snap: Snapshot, keep: set[str] | frozenset = frozenset()) -> dict:
    """Upsert future events for the round; return {added, removed, moved}. `keep`: bins that
    only other homes on the round have and that we couldn't ask about (_cover_other_homes):
    not being in this fetch isn't a removal."""
    today = date.today()
    existing = db.scalars(
        select(CollectionEvent).where(CollectionEvent.round_key == round_key,
                                      CollectionEvent.date >= today)
    ).all()
    # Events filled from a neighbour by the verify step aren't this address's to diff: a
    # fetch that doesn't list them isn't a removal. If this fetch does list one, adopt it.
    filled = set(db.scalars(select(Snapshot.id).where(Snapshot.round_key == round_key,
                                                      Snapshot.source.in_(BORROWED_SOURCES))).all())
    borrowed = {(e.bin_type_id, e.date): e for e in existing if e.snapshot_id in filled}
    have = {(e.bin_type_id, e.date): e for e in existing
            if e.snapshot_id not in filled and e.bin_type_id not in keep}
    want: dict[tuple[str, date], RawCollection] = {}
    for i in items:
        bt = get_or_create_bin_type(db, council, i.label)
        want[(bt.id, i.date)] = i
    for key in want.keys() & borrowed.keys():
        borrowed[key].snapshot_id = snap.id
        have[key] = borrowed[key]
    for key in want.keys() & have.keys():
        have[key].moved_from = have[key].moved_from or want[key].usual
    # Moved by the council's Christmas page, and its lookup never heard: it goes on giving the usual
    # day (Fri 1 Jan), or once that's gone, nothing (on Boxing Day, no word of Fri 25 Dec's bins being
    # on Mon 28 Dec). They're still coming, on the day the page says.
    for key, e in [*have.items(), *borrowed.items()]:
        usual = e.moved_from
        if key not in want and usual and (usual <= today < e.date or (key[0], usual) in want) and sent_to(
                council.gss_code, e.bin_type.council_label, e.bin_type.category.value, usual) == e.date:
            want.pop((key[0], usual), None)
            have.pop(key, None), borrowed.pop(key, None)
    # Dates we projected while the council was quiet give way to the council's own, up to as
    # far ahead as this fetch tells us about that bin; beyond that they stay until it does.
    projected = set(db.scalars(select(Snapshot.id).where(Snapshot.round_key == round_key,
                                                         Snapshot.source == "projected")).all())
    reach: dict[str, date] = {}
    for bt_id, d in want:
        reach[bt_id] = max(d, reach.get(bt_id, d))
    unprojected = []
    for key, e in borrowed.items():
        if key not in want and e.snapshot_id in projected and key[0] in reach \
                and key[1] <= reach[key[0]]:
            unprojected.append({"bin_type_id": key[0], "date": key[1].isoformat()})
            db.delete(e)

    added, removed, moved = [], [], []
    for key in sorted(want.keys() - have.keys(), key=lambda k: k[1]):
        bt_id, d = key
        ev = CollectionEvent(round_key=round_key, bin_type_id=bt_id, date=d, snapshot_id=snap.id,
                             moved_from=want[key].usual)
        # Detect a move: same bin, a date within +-7 days that disappeared. Not today's: a site
        # that only shows the next date drops today's once it's been collected (Brighton, Dec
        # 2026: "moved Fri 11 Dec -> Fri 18 Dec" went to 7 people the evening it was emptied).
        # In order, and each once: a weekly bin has others within the week (Fri 25 Dec -> Mon 28 Dec
        # was put to people as "Fri 1 Jan -> Mon 28 Dec").
        told = {(m["bin_type_id"], m["from"]) for m in moved}
        gone = sorted(k[1] for k in have.keys() - want.keys()
                      if k[0] == bt_id and k[1] > today and (k[0], k[1].isoformat()) not in told
                      and (k[1] == want[key].usual if want[key].usual else abs((k[1] - d).days) <= 7))
        if gone:
            ev.moved_from = gone[0]
            moved.append({"bin_type_id": bt_id, "from": gone[0].isoformat(), "to": d.isoformat()})
        else:
            added.append({"bin_type_id": bt_id, "date": d.isoformat()})
        db.add(ev)
    for key in have.keys() - want.keys():
        if key[1] <= today:
            continue  # today's collection, no longer listed because it's done: keep it, no change
        if not any(m["from"] == key[1].isoformat() and m["bin_type_id"] == key[0] for m in moved):
            removed.append({"bin_type_id": key[0], "date": key[1].isoformat()})
        db.delete(have[key])
    db.flush()
    diff = {"added": added, "removed": removed, "moved": moved}
    if unprojected:
        diff["unprojected"] = unprojected
    return diff


def _mark_failure(db: Session, council: Council, error: str, retryable: bool):
    council.failure_count += 1
    council.last_error = error
    council.last_checked_at = now()
    if not retryable or council.failure_count >= 3:
        if council.status != CouncilStatus.broken:
            db.add(ChangeLog(scope="council", scope_id=council.id, kind="adapter_broken",
                             diff={"error": error}))
        council.status = CouncilStatus.broken
    elif council.status == CouncilStatus.ok:
        council.status = CouncilStatus.degraded


def _mark_success(council: Council):
    if council.status in (CouncilStatus.broken, CouncilStatus.degraded):
        council.status = CouncilStatus.ok
    council.failure_count = 0
    council.last_error = None
    council.last_checked_at = now()


# ------------------------------------------------------------------ read model


# Residents who picked a bin's colour on the website teach it to everyone else: one pick is
# enough for their own round (same street, same bins), two agreeing picks for the council.
ROUND_PICKS, COUNCIL_PICKS = 1, 2


def resident_colour(db: Session, bt: BinType, round_key: str | None = None) -> str | None:
    """The colour residents chose for this council bin, if enough of them agree."""
    from collections import Counter

    rows = db.execute(
        select(UserBinSetting.colour, Property.round_key)
        .join(User, User.id == UserBinSetting.user_id)
        .join(Property, Property.id == User.property_id)
        .where(UserBinSetting.bin_type_id == bt.id, UserBinSetting.colour.is_not(None))
    ).all()
    for scope, need in ((round_key, ROUND_PICKS), (None, COUNCIL_PICKS)):
        picks = Counter(c for c, rk in rows if scope is None or rk == scope)
        top = picks.most_common(2)
        if top and top[0][1] >= need and (len(top) == 1 or top[0][1] > top[1][1]):
            return top[0][0]
    return None


def known_colour(db: Session, bt: BinType, round_key: str | None = None) -> str | None:
    """A council bin's colour, best source first: the council's own name for it ("Blue lidded
    bin"), what residents picked (round, then council), the colour the council publishes
    (council_colours.json). None: we don't know, so the site asks."""
    return (bt.colour or resident_colour(db, bt, round_key)
            or council_colour(bt.council.gss_code if bt.council else None, bt.category.value))


def recycling_containers(db: Session, bt: BinType, round_key: str | None,
                         categories: set[str]) -> list[tuple[str, str]]:
    """The several colours a council's one "Recycling" collection goes out in (see
    normalize.split_recycling), when nothing better says which: the council's label names no
    colour, residents haven't agreed one, and glass or paper isn't listed as its own bin here."""
    from app.services.normalize import split_recycling

    if (bt.category.value != "recycling" or bt.colour or categories & {"glass", "paper"}
            or resident_colour(db, bt, round_key)):
        return []
    return split_recycling(bt.council.gss_code if bt.council else None)


# A council bin's frequency, learned from the postcodes where we've watched it: needs this many
# gaps between real collection dates in total, nearly all agreeing.
LEARN_MIN_GAPS, LEARN_AGREEMENT = 3, 0.8


def learned_interval(db: Session, bin_type_id: str, exclude_round: str | None = None,
                     today: date | None = None) -> int | None:
    """How many days apart the council collects this bin, from the other rounds that have it.
    "240 Litre Refuse" is fortnightly on one West Oxfordshire postcode because it is on all
    of them. Dates we projected ourselves don't count as evidence."""
    today = today or date.today()
    rows = db.execute(
        select(CollectionEvent.round_key, CollectionEvent.date)
        .outerjoin(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
        .where(CollectionEvent.bin_type_id == bin_type_id,
               CollectionEvent.date >= today - timedelta(days=120),
               (Snapshot.id.is_(None)) | (Snapshot.source != "projected"))).all()
    by_round: dict[str, set[date]] = {}
    for key, d in rows:
        if key != exclude_round:
            by_round.setdefault(key, set()).add(d)
    tally: dict[int, int] = {}
    for dates in by_round.values():
        interval, gaps = checker.observe(sorted(dates))
        if interval:
            tally[interval] = tally.get(interval, 0) + gaps
    total = sum(tally.values())
    if total < LEARN_MIN_GAPS:
        return None
    best = max(tally, key=tally.get)
    return best if tally[best] >= LEARN_AGREEMENT * total else None


def publishes_next_only(raw: dict | None) -> bool:
    """Did the council give one date per bin (its next collection) and nothing further ahead?"""
    labels = [b.get("type") or b.get("bin_type_id") for b in (raw or {}).get("bins") or []]
    return bool(labels) and len(labels) == len(set(labels))


def schedule_for(db: Session, prop: Property, with_checks: bool = False):
    """
    Bins for a round with a derived rule each. This is what step 3 shows. Frequencies go
    through the checker (checks.py), which only claims one it can back up. With
    with_checks=True returns (bins, checks).
    """
    today = date.today()
    # Include recent past dates: councils that only publish "your next collection" reveal
    # their frequency over a few weekly refreshes, and past events are kept for that.
    events = db.scalars(
        select(CollectionEvent).where(CollectionEvent.round_key == prop.round_key,
                                      CollectionEvent.date >= today - timedelta(days=70))
        .order_by(CollectionEvent.date)
    ).all()
    by_bin: dict[str, list[CollectionEvent]] = {}
    for e in events:
        by_bin.setdefault(e.bin_type_id, []).append(e)
    out = []
    categories = {evs[0].bin_type.category.value for evs in by_bin.values()
                  if any(e.date >= today for e in evs)}
    for bt_id, all_evs in by_bin.items():
        evs = [e for e in all_evs if e.date >= today]
        if not evs:
            continue
        bt = evs[0].bin_type
        gss, kind = prop.council.gss_code if prop.council else None, bt.category.value
        rule = describe_rule([e.date for e in all_evs], lambda d, k=kind, g=gss: usual_for(g, k, d))
        rule["next"] = evs[0].date.isoformat()
        colour = known_colour(db, bt, prop.round_key)
        parts = recycling_containers(db, bt, prop.round_key, categories)
        if parts:
            colour = None
        out.append({
            "bin_type_id": bt.id,
            "label": bt.council_label,
            "category": bt.category.value,
            "colour": colour,
            "colours": [c for c, _ in parts],
            # Not known, but the council only uses these few colours for it: ask between them
            "colour_options": [] if colour or parts else council_colour_options(
                bt.council.gss_code if bt.council else None, bt.category.value),
            "purpose": (f"Recycling: {colours_text(parts, detail=True)}" if parts
                        else council_purpose(bt.council_label, bt.council.gss_code if bt.council else None)
                        or PURPOSE[bt.category]),
            "days": rule["days"],
            "frequency": rule["frequency"],
            "next": rule["next"],
            "dates": [e.date.isoformat() for e in evs[:8]],
            "history": [e.date for e in all_evs],
            # Too few dates here to tell how often: what the same bin does elsewhere
            "learned_days": (learned_interval(db, bt.id, prop.round_key, today)
                             if len({e.date for e in all_evs}) < 2 else None),
        })
    order = ["recycling", "general", "food", "garden", "glass", "paper", "other"]
    out.sort(key=lambda b: order.index(b["category"]))
    council = prop.council
    found = checker.run(out, council.name if council else "Your council",
                        council.gss_code if council else None, today)
    return (out, found) if with_checks else out
