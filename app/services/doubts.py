"""
Reminders about to go out on a day nobody can vouch for.

Nothing should reach a resident unless the council's calendar and its own page agree, or a person has looked
(CLAUDE.md). For a street's list the code holds to that. For a reminder it never did: xmas_check.py would find
that a home's days disagreed with the page, or that there wasn't enough to tell, or that nobody had read the
page, and the reminder went at its usual time all the same. Only a flat disagreement made it to the board, as
one of thirty jobs with eight showing. On 24 Dec 2026 that was 21 homes, with the first reminder on the 27th.

So each evening with one of these in the next two days is a job of its own, first on the board, saying when the
first of them goes. From nine on the day itself it's Adnan's, said once. It comes off when the days agree, or
when somebody has looked and says how they know ("ops checked 1234 the council's checker gives Thu 31 Dec").

If nobody knows by the time it goes, the reminder says so (nobody_knows, asked as each one is sent, so somebody
who joined ten minutes ago is covered too). Nothing here stops or moves one.
"""
import logging
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ChangeLog, Reminder, ReminderStatus, User
from app.services.xmas_check import LAST_DAY, UNREAD, Bin, Verdict

log = logging.getLogger(__name__)

AHEAD = timedelta(hours=48)  # how long before a reminder goes that it's looked for: a night shift and a day of looks
HIS_FROM = 9  # o'clock, on the day the reminders go
SHOWN = 5  # councils a job explains
WENT = "went out unconfirmed"  # how a job ends when its evening has gone and nobody ever knew
STANDS = "dates_checked"  # ChangeLog kind: somebody has looked, and these days are right
ASK = ("The council's own bin checker settles it: write what it says in the thread under today's board. "
       "If nobody does, these go out saying we couldn't confirm the day.")
BOOKED = (ReminderStatus.scheduled, ReminderStatus.sent, ReminderStatus.done, ReminderStatus.snoozed)


def _say(d: date) -> str:
    return d.strftime("%a %-d %b")


# ---- somebody has looked -----------------------------------------------------------------------

def stands(db: Session, user: User, bins: list[Bin], today: date, how: str) -> None:
    """These days have been looked into and are right. Only these: one the council gives later is a new question."""
    db.add(ChangeLog(scope="user", scope_id=user.id, kind=STANDS, diff={
        "how": how, "days": {b.label: sorted(d.isoformat() for d in b.dates if today <= d <= LAST_DAY) for b in bins}}))
    db.commit()


def not_looked_into(db: Session, user: User, bins: list[Bin], doubtful: set[str], today: date) -> set[str]:
    """The bins in doubt with a day still to come that nobody has looked into."""
    seen: dict[str, set[str]] = {}
    for d in db.scalars(select(ChangeLog.diff).where(ChangeLog.kind == STANDS, ChangeLog.scope_id == user.id)):
        for label, days in d.get("days", {}).items():
            seen.setdefault(label, set()).update(days)
    return {b.label for b in bins if b.label in doubtful
            and any(d.isoformat() not in seen.get(b.label, ()) for d in b.dates if today < d <= LAST_DAY)}


# ---- as a reminder goes ------------------------------------------------------------------------

def nobody_knows(db: Session, user: User, r: Reminder, now: datetime) -> bool:
    """Is one of this reminder's bins in doubt right now? A check that breaks is a no: the reminder goes as usual."""
    from app.services import xmas_check, xmas_lists
    from app.services.jobs import _london, read_pages

    today, council = _london(now).date(), user.property.council if user.property else None
    if council is None or not xmas_lists.FROM <= today < LAST_DAY or r.collection_date > LAST_DAY:
        return False
    try:
        with db.begin_nested():  # so a query that fails can't take the reminder down with it
            bins = xmas_check.bins_of(db, user)
            v = xmas_check.check(bins, council.gss_code, today, read_pages(db), xmas_lists.shows_its_moves(db, council))
            doubtful = not_looked_into(db, user, bins, v.about, today) if v.about else ()
        return any(b["label"] in doubtful for b in r.bins)
    except Exception:
        log.exception("couldn't tell whether a reminder's day is in doubt")
        return False


# ---- what's about to go ------------------------------------------------------------------------

def soon(db: Session, doubted: list[tuple[User, Verdict]], now: datetime) -> dict[str, dict]:
    """One job an evening, for jobs.sync. doubted: every home the check isn't sure of, and which bins.
    A reminder that has gone stays on its evening's job till midnight, so it's still said that it went."""
    from app.services.jobs import _london, _n, who

    midnight = _london(now).replace(hour=0, minute=0, second=0, microsecond=0)
    evenings: dict[date, list] = {}
    for u, v in doubted:
        for r in db.scalars(select(Reminder).where(
                Reminder.user_id == u.id, Reminder.status.in_(BOOKED), Reminder.collection_date <= LAST_DAY,
                Reminder.send_at >= midnight.astimezone(timezone.utc), Reminder.send_at <= now + AHEAD)):
            labels = [b["label"] for b in r.bins if b["label"] in v.about]
            if labels:
                at = r.send_at if r.send_at.tzinfo else r.send_at.replace(tzinfo=timezone.utc)
                evenings.setdefault(_london(at).date(), []).append((at, r, u, v, labels))
    found = {}
    for day, rows in evenings.items():
        rows.sort(key=lambda x: (x[0], who(x[2])))
        to_go = [at for at, r, *_ in rows if r.status == ReminderStatus.scheduled]
        his = bool(to_go) and _london(now) >= midnight.replace(year=day.year, month=day.month, day=day.day, hour=HIS_FROM)
        lines = list(dict.fromkeys(f"{u.property.council.name}: {_why(v, labels)}" for _, _, u, v, labels in rows))
        found[f"soon:{day.isoformat()}"] = {
            "title": f"{_say(day)}: {_n(len(rows), 'reminder', 'reminders')} for a day nobody can vouch for",
            "lines": lines[:SHOWN] + ([f"And {len(lines) - SHOWN} more councils."] if len(lines) > SHOWN else []) + ([ASK] if his else []),
            "who": [f"{who(u)}: {', '.join(labels)} on {_say(r.collection_date)}, "
                    f"{'goes' if r.status == ReminderStatus.scheduled else 'went'} {_london(at):%H:%M}" for at, r, u, _, labels in rows],
            "needs": "adnan" if his else "claude", "due": min(to_go).isoformat() if to_go else None}
    return found


def _why(v: Verdict, labels: list[str]) -> str:
    if v.state == UNREAD:
        return "nobody has read its Christmas page yet."
    return next((w for w in v.why if any(w.startswith(x) for x in labels)), v.why[0] if v.why else "there isn't enough to tell.")
