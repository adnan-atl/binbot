"""
Looking after Binjamin from the server, without writing a script each time:

    docker exec binny-api-1 python -m app.tools.ops board
    docker exec binny-api-1 python -m app.tools.ops check            everyone's dates against their council's page
    docker exec binny-api-1 python -m app.tools.ops check hounslow
    docker exec binny-api-1 python -m app.tools.ops resident 1234    by the last four digits of their number
    docker exec binny-api-1 python -m app.tools.ops council elmbridge
    docker exec binny-api-1 python -m app.tools.ops lists            who joined in the last day, and their list
    cat entry.json | docker exec -i binny-api-1 python -m app.tools.ops add-page

Everything but add-page only reads. Streets, councils and the last four digits: never a house number,
a full phone number or what somebody wrote.
"""
import json
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.db import session_factory
from app.models import (ChangeLog, Council, Outbox, Property, Reminder, ReminderStatus, Snapshot, User, UserStatus)
from app.services import holidays, jobs, xmas_check, xmas_lists


def _day(d) -> str:
    return d.strftime("%a %-d %b")


def _councils(db, words: list[str]) -> list[Council]:
    q = " ".join(words).lower()
    return [c for c in db.scalars(select(Council).order_by(Council.name)) if q in c.name.lower() or q == c.gss_code.lower()]


def board(db, _words) -> None:
    print(jobs.board(db))
    for r in jobs.open_jobs(db):
        print(f"\n[{r.scope_id}] {r.diff['title']}")
        for x in [*r.diff.get("lines", []), *(f"  {w}" for w in r.diff.get("who", []))]:
            print("  " + x)


def check(db, words) -> None:
    today, read, states = xmas_lists._today(), jobs.read_pages(db), {}
    only = {c.id for c in _councils(db, words)} if words else None
    for u in db.scalars(select(User).where(User.status == UserStatus.active, User.phone_e164.is_not(None))):
        c = u.property.council if u.property else None
        if c is None or only is not None and c.id not in only:
            continue
        v = xmas_check.check_user(db, u, today, read, xmas_lists.shows_its_moves(db, c))
        states[v.state] = states.get(v.state, 0) + 1
        if not v.sure or only is not None:
            ours = xmas_check.not_the_councils(db, u.property.round_key, today, u)
            print(f"{v.state:8} {c.name} {jobs.who(u)}: {' '.join(v.why) or 'every date agrees'}{' ' + ours if ours else ''}")
    print(states)


def resident(db, words) -> None:
    now = datetime.now(timezone.utc)
    for u in db.scalars(select(User).where(User.phone_e164.endswith(words[0][-4:]))):
        c = u.property.council if u.property else None
        print(f"\n{jobs.who(u)} · {c.name if c else 'no council yet'} · {u.status.value}, joined {_day(u.created_at)}, "
              f"reminded at {u.reminder_time} ({u.reminder_mode.value})")
        for b in xmas_check.bins_of(db, u):
            print(f"  {b.label} ({b.category}): {', '.join(_day(d) for d in sorted(b.dates) if d >= xmas_lists._today()) or 'no dates'}")
        for s in u.bin_settings:
            if s.override_rule:
                print(f"  {s.label}: they said {s.override_rule.get('days')} {s.override_rule.get('frequency')}")
        if c:
            v = xmas_check.check_user(db, u, xmas_lists._today(), jobs.read_pages(db), xmas_lists.shows_its_moves(db, c))
            print(f"  against the council's page: {v.state} {' '.join(v.why)}")
        for r in db.scalars(select(Reminder).where(Reminder.user_id == u.id, Reminder.status == ReminderStatus.scheduled)
                            .order_by(Reminder.send_at).limit(5)):
            print(f"  booked {r.send_at:%a %-d %b %H:%M}: {', '.join(b['label'] for b in r.bins)} for {_day(r.collection_date)}")
        for o in db.scalars(select(Outbox).where(Outbox.to_phone == u.phone_e164, Outbox.created_at > now - timedelta(days=7))
                            .order_by(Outbox.created_at.desc()).limit(8)):
            print(f"  sent {o.created_at:%a %H:%M} {o.kind}{' FAILED' if o.error else ''}: {o.body.splitlines()[0][:80] if o.body else ''}")


def council(db, words) -> None:
    for c in _councils(db, words):
        homes = db.scalars(select(User).join(Property, User.property_id == Property.id).where(
            Property.council_id == c.id, User.status == UserStatus.active)).all()
        print(f"\n{c.name} {c.gss_code} · {c.status.value} · {c.adapter} · {len(homes)} residents")
        pages = holidays.pages(c.gss_code, jobs.read_pages(db))
        print("  page: " + (json.dumps(pages[0].entry, ensure_ascii=False) if pages else "nobody has read it"))
        for s in db.scalars(select(Snapshot).where(Snapshot.council_id == c.id).order_by(Snapshot.fetched_at.desc()).limit(6)):
            print(f"  {s.fetched_at:%a %-d %b %H:%M} {s.source}: " + (f"{len((s.raw or {}).get('bins', []))} dates" if s.ok else (s.error or "")[:200].replace("\n", " ")))


def lists(db, _words) -> None:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == xmas_lists.GOT, ChangeLog.detected_at > since)
                        .order_by(ChangeLog.detected_at)):
        u = db.get(User, r.scope_id)
        if u is not None:
            name = u.property.council.name if u.property and u.property.council else ""
            print(f"{r.detected_at:%H:%M} {r.diff.get('list'):8} {name} {jobs.who(u)} {r.diff.get('how', '')} {' '.join(r.diff.get('why', []))}")


def add_page(db, _words) -> None:
    """One entry or a list of them on stdin, as in app/data/christmas. Says what it did with each.
    A council that's in the folder already is left alone: putting that right takes a deploy."""
    got = json.load(sys.stdin)
    entries = got if isinstance(got, list) else [got]
    new = [e for e in entries if not isinstance(e, dict) or e.get("code") not in holidays._table()]
    for entry in new:
        print(jobs.add_page(db, entry) or f"{entry['council']}: kept")
    print(f"{len(entries) - len(new)} already in the folder")


COMMANDS = {"board": board, "check": check, "resident": resident, "council": council, "lists": lists, "add-page": add_page}


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in COMMANDS or argv[0] in ("resident", "council") and len(argv) < 2:
        print(__doc__.strip())
        return 1
    db = session_factory()()
    try:
        COMMANDS[argv[0]](db, argv[1:])
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
