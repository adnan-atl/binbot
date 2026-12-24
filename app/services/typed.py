"""
Days people typed in themselves, held against the council's own.

People type their bins in when their council can't be asked, or isn't answering that minute. Nobody
looked at them again: somebody in Norwich typed Mondays on 10 Nov 2026 while the lookup was down, it was
back within hours saying Wednesdays, and six Monday reminders went out before anyone noticed.

Every hour (check):
  1. somebody with no council calendar: see if there's a lookup for their council now, find their exact
     address if they typed that too, and failing their own home ask for a neighbour's calendar.
     monitor.refresh_stale does the asking for their own home
  2. what they typed against the calendar we hold. Different days are a job for each council, and days
     there's nothing to hold against are one job between them (services/jobs.py)

Nobody's days are changed here and nobody is messaged: the resident may be right and the lookup wrong.
Once somebody has looked into it, "ops checked 1234" takes them off until they change what they typed.
"""
import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.base import unreachable
from app.adapters.manual import expand_rule
from app.adapters.registry import BLOCKED
from app.models import (
    BinType,
    ChangeLog,
    CollectionEvent,
    CouncilStatus,
    Snapshot,
    User,
    UserBinSetting,
    UserStatus,
)
from app.services import holidays, jobs, own_days
from app.services.schedule import (
    exact_home,
    follows_council_days,
    get_or_create_council,
    moves_for,
    round_has_calendar,
    usual_for,
)
from app.services.verify import rescue_round

log = logging.getLogger(__name__)

AGREES, DIFFERS, NOTHING = "agrees", "differs", "nothing to check against"
CHECKED, ASKED = "typed_checked", "typed_neighbours"  # ChangeLog kinds
BACK = timedelta(days=28)  # how far back a bin with nothing coming up still shows its day
ASK_NEIGHBOURS = timedelta(days=7)  # it can cost an address lookup, so once a week a street


@dataclass
class Look:
    state: str
    why: list[str] = field(default_factory=list)  # in words, for Slack


# ---- one bin -----------------------------------------------------------------------------------

def compare(label: str, rule: dict, moves: dict, council: set[date], today: date,
            also: set[date] = frozenset(), only_one: bool = True, usual=lambda d: {d}) -> Look:
    """One typed bin against the council's dates for that kind of bin, as far ahead as it gives any.

    moves: what Christmas does to the typed days. Either the usual day or the moved one counts as
    agreeing: whether the council's calendar has its Christmas changes in is another check (xmas_check).
    also: days they're reminded of the same kind of bin anyway. only_one: the council has one bin of this
    kind, so a day of its they'd hear nothing about is a miss, not somebody else's paper round.
    usual: the usual days one of the council's dates can stand for (schedule.usual_for)."""
    rule = {"days": rule.get("days"), "frequency": rule.get("frequency"), "anchor": rule.get("anchor") or today.isoformat()}

    def typed(start: date, end: date) -> dict[date, date | None]:
        out = {}
        for d in expand_rule(rule, start, (end - start).days):
            to = moves.get(d.isoformat(), d.isoformat())
            out[d] = date.fromisoformat(to) if to else None
        return out

    ahead = {d for d in council if d > today}
    if not ahead:
        # Only the next date is published, and it's just gone. The last one still shows the day
        past = {d for d in council if today - BACK <= d <= today}
        if not past:
            return Look(NOTHING, [f"the council gives no dates for {label}"])
        last = max(past)
        near = typed(last - timedelta(days=14), last + timedelta(days=14))
        if usual(last) & near.keys() or last in near.values():
            return Look(AGREES)
        return Look(DIFFERS, [f"{label}: the council's last was {_say(last)}, not one of the days they typed."])
    last = max(ahead)
    mine = typed(today - timedelta(days=14), last + timedelta(days=14))
    theirs = {u for d in council for u in usual(d)}
    extra = sorted(to for d, to in mine.items() if to and today < d <= last and today < to <= last
                   and d not in theirs and to not in council)
    known = {*mine.values(), *also}
    missed = sorted(d for d in ahead - known if not usual(d) & mine.keys()) if only_one else []
    if not extra and not missed:
        return Look(AGREES)
    return Look(DIFFERS, [f"{label}: they typed {_days(extra) or 'nothing more'}, and the council has {_days(sorted(ahead))}."])


def _say(d: date) -> str:
    return d.strftime("%a %-d %b")


def _days(ds: list[date]) -> str:
    return ", ".join(map(_say, ds[:3]))


# ---- a home ------------------------------------------------------------------------------------

def typed_bins(user: User) -> list[UserBinSetting]:
    return [s for s in user.bin_settings if s.enabled and s.override_rule]


def _kind(gss: str | None, label: str, category: str) -> str:
    """"Brown bin" is garden waste in one council and recycling in the next (holidays.Page.kind)."""
    page = next(iter(holidays.pages(gss)), None)
    return page.kind(label, category) if page else category


def look(db: Session, user: User, today: date | None = None) -> Look:
    """Everything this person typed in, against the council's calendar for their home."""
    today, prop = today or date.today(), user.property
    council = prop.council if prop else None
    if council is None:
        return Look(NOTHING, ["we don't know their council"])
    gss = council.gss_code
    by_bin: dict[str, tuple[str, set[date]]] = {}
    for bt, d in db.execute(
            select(BinType, CollectionEvent.date).join(BinType, BinType.id == CollectionEvent.bin_type_id)
            .outerjoin(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
            .where(CollectionEvent.round_key == prop.round_key, CollectionEvent.date >= today - BACK,
                   (Snapshot.id.is_(None)) | (Snapshot.source != "projected"))):  # our own guesses prove nothing
        by_bin.setdefault(bt.id, (_kind(gss, bt.council_label, bt.category.value), set()))[1].add(d)

    looks = []
    for s in typed_bins(user):
        if s.override_rule.get("frequency") not in (None, "weekly") and not s.override_rule.get("anchor"):
            looks.append(Look(NOTHING, [f"nobody said which week {s.label} goes, so its dates are a guess"]))
        kind = _kind(gss, s.label, s.category.value)
        if s.bin_type_id:
            if follows_council_days(db, prop.round_key, s.bin_type_id, s.override_rule, today) \
                    and not any(d > today for d in by_bin.get(s.bin_type_id, ("", set()))[1]):
                continue  # the council's own day; they only said how often
            theirs = {s.bin_type_id: by_bin[s.bin_type_id]} if s.bin_type_id in by_bin else {}
        else:
            theirs = {i: b for i, b in by_bin.items() if b[0] == kind}
        also = set()
        for o in user.bin_settings:
            if o.id == s.id or not o.enabled or _kind(gss, o.label, o.category.value) != kind:
                continue
            if o.override_rule:
                also |= set(expand_rule({**o.override_rule, "moves": moves_for(db, prop, o, today)}, today, 60))
                also |= set(expand_rule({**o.override_rule, "moves": None}, today, 60))
            elif o.bin_type_id in by_bin:
                also |= by_bin[o.bin_type_id][1]
        dates = set().union(*(b[1] for b in theirs.values()))
        looks.append(compare(s.label, s.override_rule, moves_for(db, prop, s, today), dates, today, also,
                             len(theirs) == 1, lambda d, kind=kind: usual_for(gss, kind, d)))
    if by_bin or not looks:
        state = next((x for x in (DIFFERS, NOTHING) if any(k.state == x for k in looks)), AGREES)
        return Look(state, [w for k in looks if k.state == state for w in k.why])
    why = "we have no lookup for it" if council.status == CouncilStatus.unsupported else \
        "its site doesn't let us ask" if gss in BLOCKED else "its lookup hasn't found their home"
    return Look(NOTHING, [why])


# ---- somebody has looked into it ---------------------------------------------------------------

def _what_they_typed(user: User) -> str:
    said = sorted(json.dumps([s.label, *(s.override_rule.get(k) for k in ("days", "frequency", "anchor"))])
                  for s in typed_bins(user))
    return hashlib.sha256("".join(said).encode()).hexdigest()[:16]


def checked(db: Session, user: User) -> None:
    """What they typed has been looked into and stands, until they change it."""
    db.add(ChangeLog(scope="user", scope_id=user.id, kind=CHECKED, diff={"typed": _what_they_typed(user)}))
    db.commit()


def was_checked(db: Session, user: User) -> bool:
    now = _what_they_typed(user)
    return any(d.get("typed") == now for d in db.scalars(select(ChangeLog.diff).where(
        ChangeLog.kind == CHECKED, ChangeLog.scope_id == user.id)))


# ---- every hour --------------------------------------------------------------------------------

def people(db: Session) -> list[User]:
    return [u for u in db.scalars(select(User).where(
        User.status == UserStatus.active, User.phone_e164.is_not(None), User.property_id.is_not(None)))
        if typed_bins(u)]


def find_calendar(db: Session, user: User) -> None:
    """Something to hold their days against, for somebody whose council has given us nothing."""
    prop = user.property
    council = prop.council
    if council is None or council.gss_code in BLOCKED or round_has_calendar(db, prop.round_key):
        return
    if council.status == CouncilStatus.unsupported:  # its lookup may be newer than they are
        council = get_or_create_council(db, council.gss_code, council.name)
        if council.status == CouncilStatus.unsupported:
            return
    prop = user.property = exact_home(db, prop)
    db.flush()
    last = db.scalar(select(Snapshot).where(Snapshot.round_key == prop.round_key, Snapshot.source == "council")
                     .order_by(Snapshot.fetched_at.desc()).limit(1))
    if last is None or last.ok or unreachable(last.error or ""):
        return  # not asked yet, or a site that's down for the neighbours too
    if db.scalar(select(ChangeLog.id).where(
            ChangeLog.kind == ASKED, ChangeLog.scope_id == prop.round_key,
            ChangeLog.detected_at > datetime.now(UTC) - ASK_NEIGHBOURS).limit(1)):
        return
    db.add(ChangeLog(scope="round", scope_id=prop.round_key, kind=ASKED, diff={}))
    db.commit()  # first, so one that breaks isn't asked again every hour
    rescue_round(db, prop, wide=True)


def check(db: Session, today: date | None = None) -> dict:
    from app.services import no_days

    today = today or date.today()
    found: dict[str, dict] = {}
    stats, joined = {AGREES: 0, DIFFERS: 0, NOTHING: 0}, no_days.people(db)
    for user in people(db):
        uid = user.id
        try:
            find_calendar(db, user)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("typed: no calendar for %s", uid)
        got = look(db, user, today)
        stats[got.state] += 1
        if got.state == AGREES and own_days.adopt(db, user, today):
            db.commit()  # they told us while the council was down: its own calendar from here on
        if got.state == AGREES or was_checked(db, user) or (got.state == NOTHING and uid in joined):
            continue
        council = user.property.council
        if got.state == DIFFERS:
            job = found.setdefault(f"typed:{council.gss_code}", {
                "title": f"{council.name}: the days somebody typed in aren't the council's", "lines": [], "who": [], "needs": "claude"})
            job["lines"] = list(dict.fromkeys([*job["lines"], *got.why]))[:6]
            job["who"].append(jobs.who(user))
        else:
            job = found.setdefault("typed:unchecked", {
                "title": "Typed-in days with nothing to check them against", "who": [], "needs": "claude",
                "lines": ["A typing mistake here would go unnoticed."]})
            job["who"].append(f"{jobs.who(user)} · {council.name if council else 'no council'}: {'; '.join(got.why)}")
    jobs.sync(db, "typed", found)
    return stats
