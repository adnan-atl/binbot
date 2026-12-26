"""
Looking after Binjamin from the server, without writing a script each time:

    docker exec binny-api-1 python -m app.tools.ops board
    docker exec binny-api-1 python -m app.tools.ops board lookup     only those jobs: lookup, list, page, dates, quiet...
    docker exec binny-api-1 python -m app.tools.ops health           is it all working? After every merge
    docker exec binny-api-1 python -m app.tools.ops check            everyone's dates against their council's page
    docker exec binny-api-1 python -m app.tools.ops check hounslow
    docker exec binny-api-1 python -m app.tools.ops resident 1234    by the last four digits of their number
    docker exec binny-api-1 python -m app.tools.ops council elmbridge
    docker exec binny-api-1 python -m app.tools.ops try elmbridge    ask the council now, for a home we know there
    docker exec binny-api-1 python -m app.tools.ops typed            days people typed in, against their council's
    docker exec binny-api-1 python -m app.tools.ops checked 1234     what they typed has been looked into and stands
    docker exec binny-api-1 python -m app.tools.ops checked 1234 its checker gives Thu 31 Dec      their dates have
                                                                     been looked into and stand, and how you know
    docker exec binny-api-1 python -m app.tools.ops lists            who joined in the last day, and their list
    docker exec binny-api-1 python -m app.tools.ops saved            streets' days kept for when a council is down
    docker exec binny-api-1 python -m app.tools.ops growth           where joiners come from, where people drop out,
                                                                     which places are taking off, what to improve
    cat entry.json | docker exec -i binny-api-1 python -m app.tools.ops add-page

From Slack: "ops resident 1234" in the board's thread (services/ask.py).

Everything but add-page and checked only reads. "checked" keeps a note that takes somebody off the typed-in
days job until they change them, or off the jobs about dates in doubt until their council gives new ones; it
changes nothing they're sent. Streets, councils and the last four
digits: never a house number, a full phone number or what somebody wrote.
"""
import json
import re
import sys
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.db import session_factory
from app.models import (ChangeLog, Council, Outbox, Property, Reminder, ReminderStatus, Snapshot, User, UserStatus)
from app.services import doubts, health, holidays, jobs, saved_days, typed, xmas_check, xmas_lists
from app.services import growth as growing


def _day(d) -> str:
    return d.strftime("%a %-d %b")


def _councils(db, words: list[str]) -> list[Council]:
    q = " ".join(words).lower()
    return [c for c in db.scalars(select(Council).order_by(Council.name)) if q in c.name.lower() or q == c.gss_code.lower()]


_A_HOME = re.compile(r"\d{6,}|\b[A-Z]{1,2}\d[A-Z\d]?(\s|\+|%20)*\d[A-Z]{2}\b", re.I)


def _error(raw: str | None) -> str:
    """A scraper's error without the address number or postcode it was asked about."""
    return _A_HOME.sub("…", " ".join((raw or "").split())[:400])[:200]


def board(db, words) -> Iterator[str]:
    """Every open job, or only some kinds of them: in Slack the whole board is cut short."""
    found = jobs.open_jobs(db)
    if words:
        found = [r for r in found if r.scope_id.split(":")[0] in words]
        yield f"{len(found)} open"
    else:
        yield jobs.board(db)
    for r in found:
        yield f"\n[{r.scope_id}] {r.diff['title']}"
        for x in [*r.diff.get("lines", []), *(f"  {w}" for w in r.diff.get("who", []))]:
            yield "  " + x


def healthy(db, _words) -> Iterator[str]:
    yield from health.look(db)


def check(db, words) -> Iterator[str]:
    today, read, states = xmas_lists._today(), jobs.read_pages(db), {}
    only = {c.id for c in _councils(db, words)} if words else None
    for u in db.scalars(select(User).where(User.status == UserStatus.active, User.phone_e164.is_not(None))):
        c = u.property.council if u.property else None
        if c is None or only is not None and c.id not in only:
            continue
        v = xmas_check.check_user(db, u, today, read, xmas_lists.shows_its_moves(db, c))
        states[v.state] = states.get(v.state, 0) + 1
        mine = typed.look(db, u) if typed.typed_bins(u) else None  # the page can't tell the wrong week
        wrong = mine is not None and mine.state == typed.DIFFERS and not typed.was_checked(db, u)
        if not v.sure or only is not None or wrong:
            ours = xmas_check.not_the_councils(db, u.property.round_key, today, u)
            yield f"{v.state:8} {c.name} {jobs.who(u)}: {' '.join(v.why) or 'every date agrees'}{' ' + ours if ours else ''}{' TYPED IN WRONG? ' + ' '.join(mine.why) if wrong else ''}"
    yield str(states)


def resident(db, words) -> Iterator[str]:
    now = datetime.now(timezone.utc)
    for u in db.scalars(select(User).where(User.phone_e164.endswith(words[0][-4:]))):
        c = u.property.council if u.property else None
        wrote = f", last wrote {u.last_inbound_at:%a %-d %b %H:%M}" if u.last_inbound_at else ""
        yield (f"\n{jobs.who(u)} · {c.name if c else 'no council yet'} · {u.status.value}, joined {_day(u.created_at)}, "
               f"reminded at {u.reminder_time} ({u.reminder_mode.value}){wrote}")
        for b in xmas_check.bins_of(db, u):
            yield f"  {b.label} ({b.category}): {', '.join(_day(d) for d in sorted(b.dates) if d >= xmas_lists._today()) or 'no dates'}"
        for s in u.bin_settings:
            if s.override_rule:
                yield f"  {s.label}: they said {s.override_rule.get('days')} {s.override_rule.get('frequency')}"
        if c:
            v = xmas_check.check_user(db, u, xmas_lists._today(), jobs.read_pages(db), xmas_lists.shows_its_moves(db, c))
            yield f"  against the council's page: {v.state} {' '.join(v.why)}"
            if typed.typed_bins(u):
                mine = typed.look(db, u)
                yield f"  what they typed, against its calendar: {mine.state} {' '.join(mine.why)}"
        for r in db.scalars(select(Reminder).where(Reminder.user_id == u.id, Reminder.status == ReminderStatus.scheduled)
                            .order_by(Reminder.send_at).limit(5)):
            yield f"  booked {r.send_at:%a %-d %b %H:%M}: {', '.join(b['label'] for b in r.bins)} for {_day(r.collection_date)}"
        for o in db.scalars(select(Outbox).where(Outbox.to_phone == u.phone_e164, Outbox.created_at > now - timedelta(days=7))
                            .order_by(Outbox.created_at.desc()).limit(8)):
            # The welcome says which house he found
            said = "" if not o.body or o.kind.startswith("welcome") else f": {o.body.splitlines()[0][:80]}"
            yield f"  sent {o.created_at:%a %H:%M} {o.kind}{' FAILED' if o.error else ''}{said}"


def council(db, words) -> Iterator[str]:
    for c in _councils(db, words):
        homes = db.scalars(select(User).join(Property, User.property_id == Property.id).where(
            Property.council_id == c.id, User.status == UserStatus.active)).all()
        yield f"\n{c.name} {c.gss_code} · {c.status.value} · {c.adapter} · {len(homes)} residents"
        pages = holidays.pages(c.gss_code, jobs.read_pages(db))
        yield "  page: " + (json.dumps(pages[0].entry, ensure_ascii=False) if pages else "nobody has read it")
        for s in db.scalars(select(Snapshot).where(Snapshot.council_id == c.id).order_by(Snapshot.fetched_at.desc()).limit(6)):
            yield f"  {s.fetched_at:%a %-d %b %H:%M} {s.source}: " + (f"{len((s.raw or {}).get('bins', []))} dates" if s.ok else _error(s.error))


def try_now(db, words) -> Iterator[str]:
    """What the council's lookup says this minute. Nothing it gives is kept. Three councils at most, so
    a short name doesn't ask half the country."""
    from app.adapters.base import AdapterError
    from app.services.schedule import fetch_collections

    for c in _councils(db, words)[:3]:
        prop = db.scalar(select(Property).where(Property.council_id == c.id).order_by(Property.uprn.is_(None)).limit(1))
        if prop is None:
            yield f"{c.name}: nobody has given us an address there, so there's nothing to ask it"
            continue
        began = time.monotonic()
        try:
            dates = sorted({x.date for x in fetch_collections(c, prop)})
            said = f"works. {len(dates)} days, the next is {_day(dates[0])}" if dates else "answers, with no dates for this home"
        except AdapterError as e:
            said = f"fails: {jobs.plain(str(e))}. {_error(str(e))}"
        yield f"{c.name} {said} ({time.monotonic() - began:.0f}s)"


def typed_in(db, _words) -> Iterator[str]:
    for u in typed.people(db):
        got = typed.look(db, u)
        done = " (looked into)" if got.state != typed.AGREES and typed.was_checked(db, u) else ""
        yield f"{got.state}{done}: {u.property.council.name if u.property.council else ''} {jobs.who(u)} {' '.join(got.why)}".rstrip()


def checked(db, words) -> Iterator[str]:
    """What they typed stands. With a few words on how you know, so do their dates over Christmas."""
    how = " ".join(words[1:])
    people = typed.people(db) if not how else db.scalars(select(User).where(
        User.status == UserStatus.active, User.phone_e164.is_not(None), User.property_id.is_not(None)))
    found = [u for u in people if u.phone_e164.endswith(words[0])] if re.fullmatch(r"\d{4}", words[0]) else []
    if len(found) != 1:
        yield f"{len(found)} people{'' if how else ' with typed-in days'} have a number ending {words[0][-4:]}, so nothing was noted."
        if not how:
            yield "For dates the council gave us, say how you know they're right: ops checked 1234 its checker gives Thu 31 Dec"
        return
    u, today = found[0], xmas_lists._today()
    if typed.typed_bins(u):
        typed.checked(db, u)
        yield f"{jobs.who(u)}: noted. They're off the job from the next hourly check, until they change their days."
    if how:
        bins = xmas_check.bins_of(db, u)
        doubts.stands(db, u, bins, today, how)
        for b in bins:
            yield f"{jobs.who(u)}: {b.label} stands for {', '.join(_day(d) for d in sorted(b.dates) if today <= d <= xmas_check.LAST_DAY) or 'no dates yet'}"


def lists(db, _words) -> Iterator[str]:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == xmas_lists.GOT, ChangeLog.detected_at > since)
                        .order_by(ChangeLog.detected_at)):
        u = db.get(User, r.scope_id)
        if u is not None:
            name = u.property.council.name if u.property and u.property.council else ""
            yield f"{r.detected_at:%H:%M} {r.diff.get('list'):8} {name} {jobs.who(u)} {r.diff.get('how', '')} {' '.join(r.diff.get('why', []))}"


def saved(db, _words) -> Iterator[str]:
    yield from saved_days.look(db)


def growth(_db, _words) -> Iterator[str]:
    yield from growing.text(growing.latest())


def add_page(db, _words) -> Iterator[str]:
    """One entry or a list of them on stdin, as in app/data/christmas. Says what it did with each.
    A council that's in the folder already is left alone: putting that right takes a deploy."""
    got = json.load(sys.stdin)
    entries = got if isinstance(got, list) else [got]
    new = [e for e in entries if not isinstance(e, dict) or e.get("code") not in holidays._table()]
    for entry in new:
        yield jobs.add_page(db, entry) or f"{entry['council']}: kept"
    yield f"{len(entries) - len(new)} already in the folder"


READS = {"board": board, "health": healthy, "check": check, "resident": resident, "council": council, "try": try_now, "lists": lists, "saved": saved,
         "typed": typed_in, "growth": growth}
NOTES = {"checked": checked}  # keeps a note, and can be asked for from Slack too (services/ask.py)
COMMANDS = {**READS, **NOTES, "add-page": add_page}
ABOUT_ONE = {"resident", "council", "try", "checked"}  # these need to know who or which


def knows(words: list[str]) -> bool:
    return bool(words) and words[0] in COMMANDS and (words[0] not in ABOUT_ONE or len(words) > 1)


def main(argv: list[str]) -> int:
    if not knows(argv):
        print(__doc__.strip())
        return 1
    db = session_factory()()
    try:
        for line in COMMANDS[argv[0]](db, argv[1:]):
            print(line)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
