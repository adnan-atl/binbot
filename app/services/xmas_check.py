"""
Does a home's calendar agree with the council's own Christmas page?

Two readings that know nothing of each other: the dates the council's lookup gives for this home,
and what the council's Christmas page says moves (app/data/christmas, holidays.py). When they agree a
street list can go out with nobody looking (Adnan's rule, 22 Dec 2026). When they don't, one of
them is wrong, and that's a job for someone (services/jobs.py), not a guess.

How: a bin goes out on the same day every one to four weeks. We look for the round that gives
exactly the dates in the calendar once the page's moves are applied. No such round, and we say
what's off: a date the page moves, or one it never mentions.

Nothing here changes anybody's dates.
"""
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BinType, CollectionEvent, Snapshot, User, UserBinSetting
from app.services import holidays
from app.services.normalize import describe_rule, is_daily

LAST_DAY = date(2027, 1, 9)  # the last day a list covers: New Year moves ripple into that week
SINCE, UNTIL = date(2026, 11, 30), date(2027, 2, 7)  # the dates that show what a bin's round is
CLOSED = (date(2026, 12, 25), date(2027, 1, 1))  # nobody collects, unless the page has them working
EVERY = (7, 14, 21, 28)

# Every date agrees | they agree, but the council hasn't published them all yet | there isn't enough
# to tell | they disagree | nobody has read the council's page
OK, SO_FAR, UNSURE, DIFFERS, UNREAD = "ok", "so_far", "unsure", "differs", "unread"
ORDER = (OK, SO_FAR, UNSURE, DIFFERS)  # a home is as good as its worst bin


@dataclass
class Bin:
    label: str
    category: str
    dates: set[date] = field(default_factory=set)


@dataclass
class Verdict:
    state: str
    why: list[str] = field(default_factory=list)  # in words, for Slack
    until: date = LAST_DAY  # the last day nothing can be missing from: after it, a bin's dates may have run out
    about: set[str] = field(default_factory=set)  # the bins it isn't sure of, by label

    @property
    def sure(self) -> bool:
        return self.state in (OK, SO_FAR)


def _say(d: date) -> str:
    return d.strftime("%a %-d %b")


# ---- one bin -----------------------------------------------------------------------------------

def _back(d: date, moves: dict) -> list[date]:
    """The usual days whose bins go out on d: itself, unless the page moves it, and any moved here."""
    return ([] if d in moves else [d]) + [u for u, to in moves.items() if to == d]


def _calm(d: date, moves: dict) -> bool:
    """A day the page doesn't touch, so it shows the bin's usual day."""
    return d not in moves and d not in moves.values()


def _round(every: int, starts, lo: date, hi: date, moves: dict) -> set[date]:
    """When a round's bins go out between lo and hi. starts: each day it's on, as a day number."""
    out = set()
    for n in range(lo.toordinal() - 21, hi.toordinal() + 22):
        if n % every in starts:
            d = moves.get(date.fromordinal(n), date.fromordinal(n))
            if d is not None and lo <= d <= hi:
                out.add(d)
    return out


def rounds(past: list[date], ahead: list[date], today: date, moves: dict) -> list[tuple[int, frozenset[int]]]:
    """Every regular round that gives exactly the dates ahead, with the page's moves applied, and
    that the last dates before Christmas fit. There can be a hole between those (a lookup that
    failed one week), so a round with none missing wins over one with some."""
    tomorrow, last = today + timedelta(days=1), ahead[-1] if ahead else today
    known = past + ahead

    def fits(every: int, starts) -> tuple[int, int, frozenset[int]] | None:
        if _round(every, starts, tomorrow, last, moves) != set(ahead):
            return None
        before = {d for d in _round(every, starts, past[0], today, moves) if _calm(d, moves)} if past else set()
        return (len(before - set(past)), every, frozenset(starts)) if set(past) <= before else None

    found = [hit for every in EVERY for start in sorted({u.toordinal() % every for d in known for u in _back(d, moves)})
             if (hit := fits(every, {start}))]
    holes = min((h for h, *_ in found), default=0)
    return [(every, starts) for h, every, starts in found if h == holes]


def twice_a_week(past: list[date], ahead: list[date], today: date, moves: dict) -> list[tuple[int, frozenset[int]]]:
    """A flat's Monday and Thursday bins: every week on the days seen at least twice, with nothing
    missing and nothing over. Any looser and a wrong date passes for a second bin day."""
    calm = [d.weekday() for d in past + ahead if _calm(d, moves)]
    days = {(date.min + timedelta(days=w)).toordinal() % 7 for w in set(calm) if calm.count(w) > 1}
    if len(days) < 2 or not ahead:
        return []
    then = {d for d in _round(7, days, past[0], today, moves) if _calm(d, moves)} if past else set()
    right = then == set(past) and _round(7, days, today + timedelta(days=1), ahead[-1], moves) == set(ahead)
    return [(7, frozenset(days))] if right else []


def check_bin(b: Bin, moves: dict, today: date, home_days=frozenset(), shows: bool = False) -> tuple[str, str]:
    """(state, what's off) for one bin. For a council that only publishes the next date: home_days
    is the weekday the home's other bins go out on, and shows whether its lookup is known to have
    its Christmas changes in it."""
    # Two are enough to know the day. What was collected during the changes themselves doesn't
    # count: the calendar can hold both the old day and the new one.
    before = sorted(d for d in b.dates if SINCE <= d <= today and _calm(d, moves))
    # Unless they're all there is. Two Cotswold homes joined on 23 Dec with nothing but Thu 24 Dec and dates we'd
    # carried on from it, a day early. At midnight the 24th was behind us, what was left fitted a Thursday round,
    # and the job on the board closed by itself with the wrong days still booked.
    gone = sorted(d for d in b.dates if SINCE <= d <= today and _back(d, moves))  # a day something does go out
    if gone and not before and any(today < d <= UNTIL for d in b.dates):
        return check_bin(b, moves, gone[0] - timedelta(days=1), home_days, shows)
    past = before[-2:]
    ahead = sorted(d for d in b.dates if today < d <= UNTIL)
    shown = [d for d in ahead if d <= LAST_DAY]
    if len(past) + len(ahead) > 1:
        fits = rounds(past, ahead, today, moves) or twice_a_week(before, ahead, today, moves)
        if fits:
            after = (ahead[-1] if ahead else today) + timedelta(days=1)
            more = after <= LAST_DAY and any(_round(every, starts, after, LAST_DAY, moves) for every, starts in fits)
            return (SO_FAR if more else OK), ""
    days = {d.weekday() for d in past + ahead if _calm(d, moves)}
    for d in shown:
        back = _back(d, moves)
        if not back or (days and not any(u.weekday() in days for u in back)):
            to = moves.get(d, d)
            return DIFFERS, (f"{b.label} is down for {_say(d)}. " + (
                "The page has no collection that day." if d in moves and to is None else
                f"The page moves that day to {_say(to)}." if d in moves else
                "The page doesn't mention it, and it isn't the usual day."))
    if len(past) + len(ahead) > 1:
        return UNSURE, (f"{b.label}: the dates don't follow a round we can check "
                        f"({', '.join(map(_say, past + shown)) or 'none soon'}).")
    if not shown:
        return SO_FAR, ""  # nothing to say about it yet
    # One date and no history. It's right unless it's a day the page moves something away from:
    # Mon 28 Dec could be Friday's bins, a day late, or Monday's, not moved yet.
    d = shown[0]
    if d in moves and not shows and not any(u.weekday() in home_days for u in _back(d, moves)):
        return UNSURE, f"{b.label}: only {_say(d)} is published, and the page moves that day too."
    if d.weekday() >= 5 and d not in moves.values():
        return DIFFERS, f"{b.label} is down for {_say(d)}, a weekend the page doesn't mention."
    return SO_FAR, ""


def runs_out(b: Bin, moves: dict, today: date) -> date | None:
    """The first day this bin could go out with the calendar saying nothing, up to LAST_DAY. Its dates give
    the round. A single date can't say how often, so it could be every week. 23 Dec 2026, Cornwall: food had
    only Wed 23 Dec published, so a list gave Thu 31 Dec as recycling alone, and food goes that day too."""
    past = sorted(d for d in b.dates if SINCE <= d <= today and _calm(d, moves))
    ahead = sorted(d for d in b.dates if today < d <= UNTIL)
    if not ahead and b.category == "garden":
        return None  # garden waste stops for the winter, and the council says so by giving no dates
    # Its only date so far may be one the page touches: Brighton's food on Wed 23 Dec, when Christmas Eve's moves there
    past = past or ([] if ahead else sorted(d for d in b.dates if SINCE <= d <= today)[-1:])
    if not past and not ahead:
        return None
    after = (ahead[-1] if ahead else today) + timedelta(days=1)
    fits = []
    if len(past[-2:]) + len(ahead) > 1:
        fits = rounds(past[-2:], ahead, today, moves) or twice_a_week(past, ahead, today, moves)
    if not fits:
        last = (past + ahead)[-1]
        fits = [(7, {u.toordinal() % 7}) for u in _back(last, moves) or [last]]
    return min((d for every, starts in fits for d in _round(every, starts, after, LAST_DAY, moves)), default=None)


# ---- a home ------------------------------------------------------------------------------------

def check(bins: list[Bin], gss: str | None, today: date, read: dict | None = None, shows: bool = False) -> Verdict:
    """All of a home's bins against its council's page. read: pages read since the last deploy.

    A page can have a timetable for each area, and only the calendar knows which one a home is in. So
    it has to fit all of them, or fit one and have a day that one moved. A home still on its usual
    days fits an area where nothing moves just as well as one nobody has put the changes in for."""
    pages = holidays.pages(gss, read)
    if not pages:
        ends = [d for b in bins if (d := runs_out(b, {}, today))]
        return Verdict(UNREAD, ["Nobody has read this council's Christmas page yet."],
                       min(ends, default=LAST_DAY + timedelta(days=1)) - timedelta(days=1), {b.label for b in bins})
    bins = [b for b in bins if b.dates and not is_daily(describe_rule(sorted(b.dates))["days"])]
    found = [(_against(bins, page, today, shows), page) for page in pages]
    best = min((v for v, _ in found), key=lambda v: ORDER.index(v.state))
    best.until = min((v.until for v, _ in found if v.sure), default=best.until)
    if best.sure and not all(v.sure for v, _ in found) and not any(v.sure and _has_moved(bins, page) for v, page in found):
        return Verdict(UNSURE, ["The page has a timetable for each area, and nothing here shows which one this home is on."],
                       about={b.label for b in bins})
    return best


def _has_moved(bins: list[Bin], page: "holidays.Page") -> bool:
    """One of these bins is down for a day this timetable moves it to, off its own weekday."""
    for b in bins:
        moves = (page.moves(page.kind(b.label, b.category), holidays.goes_often(b.dates)) or [{}])[0]
        days = {d.weekday() for d in b.dates if d >= SINCE and _calm(d, moves)}
        if any(to in b.dates and to.weekday() not in days and usual.weekday() in days for usual, to in moves.items() if to):
            return True
    return False


def _against(bins: list[Bin], page: "holidays.Page", today: date, shows: bool) -> Verdict:
    states, why, about = [], [], set()
    bins = [Bin(b.label, page.kind(b.label, b.category), b.dates) for b in bins]
    said = [page.moves(b.category, holidays.goes_often(b.dates)) for b in bins]
    calm = [{d.weekday() for d in b.dates if _calm(d, (moves or [{}])[0])} for b, moves in zip(bins, said)]
    for i, b in enumerate(bins):
        others = set().union(*calm[:i], *calm[i + 1:])
        state, reason = _one(b, page, said[i], today, others if len(others) == 1 else frozenset(), calm[i], shows)
        states.append(state)
        if state not in (OK, SO_FAR):
            about.add(b.label)
        if reason:
            why.append(reason)
    works = page.as_usual | {to for moves in said if moves for m in moves for to in m.values() if to}
    for d in CLOSED:
        if today < d <= LAST_DAY and d not in works and any(d in b.dates for b in bins):
            states.append(DIFFERS)
            about |= {b.label for b in bins if d in b.dates}
            why.append(f"There's a collection on {_say(d)}, and the page doesn't say they work that day.")
    out = [_one_runs_out(b, page, moves, today) for b, moves in zip(bins, said)]
    until = min([d - timedelta(days=1) for d in out if d], default=LAST_DAY)
    return Verdict(max(states, key=ORDER.index, default=SO_FAR), why, until, about)


def _one(b: Bin, page: "holidays.Page", said: list[dict] | None, today: date, others, days: set[int],
         shows: bool) -> tuple[str, str]:
    if said is None:
        soon = any(today < d <= LAST_DAY for d in b.dates)
        return (UNSURE, f"{b.label}: the page doesn't say what happens to garden waste.") if soon else (OK, "")
    if page.calendar and not any(to for m in said for to in m.values()):
        # "Check your calendar, it has the changes in": then what it says is the page's word, unless
        # it still has the bin on a day the page says is moving, or in a break (Wiltshire's garden waste)
        off = sorted(d for d in b.dates if today < d <= LAST_DAY and d in said[0])
        if off:
            return DIFFERS, f"{b.label} is down for {_say(off[0])}. The page has no collection that day."
        moving = page.left_open(b.category, holidays.goes_often(b.dates))
        usual = {d.weekday() for d in b.dates if SINCE <= d < moving[0]} if moving else set()
        for d in moving:
            if today < d <= LAST_DAY and d in b.dates and (not usual or d.weekday() in usual):
                return UNSURE, f"{b.label} is still down for {_say(d)}, and the page says that day moves."
        return (SO_FAR if _runs_out(b) else OK), ""
    for d in page.left_open(b.category, holidays.goes_often(b.dates)):
        if today < d <= LAST_DAY and (not days or d.weekday() in days):
            return UNSURE, f"{b.label}: the page says {_say(d)} moves, but not to when for every home."
    return min((check_bin(b, moves, today, others, shows) for moves in said), key=lambda r: ORDER.index(r[0]))


def _one_runs_out(b: Bin, page: "holidays.Page", said: list[dict] | None, today: date) -> date | None:
    if said is None:
        return None  # garden waste the page says nothing about: any in the list holds it (_one)
    if page.calendar and not any(said):
        # No table to say what moves when, so a day early counts too
        ds = sorted(d for d in b.dates if d >= SINCE)
        if not ds or ds[-1] <= today and b.category == "garden":
            return None
        gap = min((y - x for x, y in zip(ds, ds[1:])), default=timedelta(days=7))
        d = max(ds[-1] + gap - timedelta(days=1), max(ds[-1], today) + timedelta(days=1))
        return d if d <= LAST_DAY else None
    return min((d for moves in said if (d := runs_out(b, moves, today))), default=None)


def _runs_out(b: Bin) -> bool:
    """Its published dates may stop before the last day a list covers."""
    ds = sorted(b.dates)
    return len(ds) < 2 or ds[-1] + min(y - x for x, y in zip(ds, ds[1:])) <= LAST_DAY


# ---- from the database -------------------------------------------------------------------------

def bins_of(db: Session, user: User) -> list[Bin]:
    """A resident's bins with every date we hold: what's coming, as they'll be reminded, and what
    the council had for the weeks before."""
    from app.services.reminders import effective_collections

    out: dict[str, Bin] = {}
    for d, bins in effective_collections(db, user).items():
        for b in bins:
            out.setdefault(b["setting_id"], Bin(b["label"], b["category"])).dates.add(d)
    if user.property is not None:
        for s in db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id)):
            if not s.enabled or not s.bin_type_id or s.override_rule or s.id not in out and s.category.value == "garden":
                continue
            before = set(db.scalars(select(CollectionEvent.date).where(
                CollectionEvent.round_key == user.property.round_key,
                CollectionEvent.bin_type_id == s.bin_type_id, CollectionEvent.date >= SINCE)))
            if before:  # with nothing to come, too: that bin's next date isn't out yet
                out.setdefault(s.id, Bin(s.label, s.category.value)).dates |= before
    return list(out.values())


def bins_on(db: Session, round_key: str) -> list[Bin]:
    """The same for a road nobody has signed up from (a relative's postcode)."""
    out: dict[str, Bin] = {}
    for bt_id, d in db.execute(select(CollectionEvent.bin_type_id, CollectionEvent.date).where(
            CollectionEvent.round_key == round_key, CollectionEvent.date >= SINCE)):
        if bt_id not in out:
            bt = db.get(BinType, bt_id)
            out[bt_id] = Bin(bt.council_label, bt.category.value)
        out[bt_id].dates.add(d)
    return list(out.values())


def check_user(db: Session, user: User, today: date, read: dict | None = None, shows: bool = False) -> Verdict:
    council = user.property.council if user.property else None
    return check(bins_of(db, user), council.gss_code if council else None, today, read, shows)


def only_the_councils(db: Session, user: User, bins: list[Bin]) -> list[Bin]:
    """These bins without the dates we carried on ourselves. When what's left agrees with the page, it's
    our sums that are out and not the council (Cotswold, 23 Dec 2026: the board said its calendar and
    its page disagreed, and two reminders that were right were nearly taken back)."""
    ours = set(db.execute(
        select(UserBinSetting.label, CollectionEvent.date)
        .join(CollectionEvent, CollectionEvent.bin_type_id == UserBinSetting.bin_type_id)
        .join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
        .where(UserBinSetting.user_id == user.id, CollectionEvent.round_key == user.property.round_key,
               Snapshot.source == "projected")).tuples())
    return [Bin(b.label, b.category, {d for d in b.dates if (b.label, d) not in ours}) for b in bins] if ours else bins


def not_the_councils(db: Session, round_key: str | None, today: date, user: User | None = None) -> str:
    """Why these dates aren't the council's own word, so agreeing with its page proves nothing:
    the resident told us the day, or we carried the round on ourselves. Empty when they are."""
    from app.services.schedule import follows_council_days

    if user is not None:
        # How often a bin goes out doesn't count, as long as the day is the council's
        mine = [s.label for s in db.scalars(select(UserBinSetting).where(
            UserBinSetting.user_id == user.id, UserBinSetting.enabled.is_(True)))
            if s.override_rule and not (s.bin_type_id and follows_council_days(
                db, round_key or "", s.bin_type_id, s.override_rule, today))]
        if mine:
            return f"They told us the day for {', '.join(mine)} themselves."
    if round_key and db.scalar(select(CollectionEvent.id).join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                               .where(CollectionEvent.round_key == round_key, CollectionEvent.date > today,
                                      CollectionEvent.date <= LAST_DAY, Snapshot.source == "projected").limit(1)):
        return "Some of the dates are worked out from the usual round, not published by the council."
    return ""
