"""
Jobs: what needs looking into, one per problem, from the moment it shows until it's gone.

22 Dec 2026, the first busy evening: #binjamin-inbox got 67 posts in five hours. Eleven were raw
errors from lookups, the same two residents came up eight times (every deploy made the watchdog
forget it had said so) and 21 tagged Adnan. So a problem is one row here. It's said once, on a board
that's kept up to date (board), and it comes off by itself when the server sees it's gone, whoever
fixed it.

A job's key is "<kind>:<what it's about>":
  reply   a resident is waiting for an answer in #binjamin-inbox
  page    someone joined from a council whose Christmas page nobody has read
  list    a street list is held until its dates can be confirmed
  soon    an evening whose reminders include days nobody can vouch for (services/doubts.py). First on the board
  dates   a council's calendar and its own Christmas page disagree about a home
  stuck   someone finished joining and said hi, and their reminders still aren't on
  lookup  a council's lookup is failing, for people signing up or in the nightly check (services/lookup_check.py)
  addresses  the address search is failing, so people joining have to type their house number
  spend   far more address lookups than people joining, and each one costs money
  days    people who've just joined and their council has given us no days for them (services/no_days.py)
  quiet   a resident with nothing coming up: their council's calendar may have stopped
  typed   days somebody typed in that aren't the council's, or that nothing can confirm (services/typed.py)
  undelivered  WhatsApp took a reminder, then said it never arrived
  backup  the daily database backup has stopped working (services/backups.py)

Who it needs: "claude" is on the board only, and Claude works through them (docs/running-it.md).
"adnan" is also posted once with his name on it, so nothing is unless only a person can do it: a
reply to tick, our WhatsApp account itself, a backup to mend on the server, or a reminder that goes tonight
for a day nobody has been able to confirm.
"""
import hashlib
import logging
import re
import socket
import threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import session_factory
from app.models import (
    ChangeLog,
    Council,
    InboxThread,
    Outbox,
    Reminder,
    ReminderStatus,
    Snapshot,
    User,
    UserStatus,
)
from app.services import holidays

log = logging.getLogger(__name__)

JOB, BOARD, PAGE = "job", "job_board", "council_page"  # ChangeLog kinds
SHOWN = 8  # jobs listed on the board before "and 4 more"
SLACK_EDIT = 3900  # Slack edits a message up to 4,000 characters
STILL_FAILING = timedelta(hours=2)  # a lookup that failed this recently isn't mended yet
QUIET = timedelta(seconds=30)  # people write in bursts: Claude is woken once they've stopped
WAKE_AGAIN = timedelta(minutes=5)  # waking Claude didn't work: when to try again
TOO_LONG = timedelta(minutes=20)  # nobody has written an answer in this long: Adnan is told
ASK_AGAIN = timedelta(minutes=15)  # how often we see whether the address search is back
NO_ADDRESS = "needs uprn"  # a lookup that couldn't be tried without the exact address (adapters/base.py)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _london(at: datetime | None = None) -> datetime:
    return (at or _now()).astimezone(ZoneInfo("Europe/London"))


def _at(iso: str) -> datetime:
    return datetime.fromisoformat(iso)


# ---- one job -----------------------------------------------------------------------------------

def open_jobs(db: Session, kind: str = "") -> list[ChangeLog]:
    """What's open now: Adnan's first, then what has to be settled by a certain time, then the oldest."""
    rows = [r for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == JOB, ChangeLog.scope == "job",
                                                          ChangeLog.scope_id.startswith(f"{kind}:" if kind else ""))
                                  .order_by(ChangeLog.detected_at)) if not r.diff.get("closed")]
    return sorted(rows, key=lambda r: (r.diff.get("needs") != "adnan", r.diff.get("due") or "z"))


def raise_job(db: Session, key: str, title: str, lines: list[str] = (), who: list[str] = (),
              needs: str = "claude", **more) -> bool:
    """Open a job, or bring the open one up to date. True when it's new. more: anything else to keep
    with it (link: where in Slack; raw: the error as it came, for whoever mends it)."""
    key, now = key[:64], _now().isoformat()
    row = next((r for r in open_jobs(db) if r.scope_id == key), None)
    if row is not None:
        d = row.diff
        row.diff = {**d, "title": title, "lines": list(lines), "last": now, "times": d.get("times", 1) + 1,
                    "who": list(dict.fromkeys([*d.get("who", []), *who])), "needs": needs, **more}
        db.commit()
        return False
    db.add(ChangeLog(scope="job", scope_id=key, kind=JOB, diff={
        "title": title, "lines": list(lines), "who": list(dict.fromkeys(who)), "needs": needs,
        "last": now, "times": 1, **more}))
    db.commit()
    log.info("job: %s (%s)", key, title)
    return True


def settle(db: Session, key: str, how: str = "") -> bool:
    """The problem has gone."""
    rows = [r for r in open_jobs(db) if r.scope_id == key[:64]]
    for r in rows:
        r.diff = {**r.diff, "closed": _now().isoformat(), "how": how}
    db.commit()
    return bool(rows)


def sync(db: Session, kind: str, found: dict[str, dict]) -> None:
    """Everything of one kind that's wrong now: {key: title, lines, who, needs}. What isn't in it
    any more has gone."""
    for key, job in found.items():
        same = next((r for r in open_jobs(db, kind) if r.scope_id == key[:64]), None)
        if same is None or any(same.diff.get(k) != v for k, v in job.items()):
            raise_job(db, key, **{**job, "who": job.get("who", [])})
            row = next(r for r in open_jobs(db, kind) if r.scope_id == key[:64])
            row.diff = {**row.diff, "who": list(job.get("who", []))}  # who it's about now, not who it was
            db.commit()
    for r in open_jobs(db, kind):
        if r.scope_id not in {k[:64] for k in found}:
            settle(db, r.scope_id, "gone when last checked")


# ---- the kinds that need more than a line ------------------------------------------------------

NOT_FOUND = "it couldn't find that address"
_PLAIN = (  # what a scraper says -> what it means
    (("dates have all passed",), "every date it gives has passed"),
    (("403", "forbidden", "blocked", "blocks", "incapsula", "cloudflare", "captcha"), "its site refuses our server"),
    (("handshake",), "its site is down"),
    (("ssl", "certificate"), "its site has a broken security certificate"),
    (("timeout", "timed out", "took too long"), "its site didn't answer in time"),
    (("connection", "resol", "max retries", "unreachable", "502", "503", "504", "500", "server error"), "its site is down"),
    (("no bin", "no collection", "not found", "no address", "uprn", "404"), NOT_FOUND),
)


def plain(error: str | None) -> str:
    """A lookup's error in a few words. The raw one stays in the snapshot for whoever fixes it."""
    e = (error or "").lower()
    return next((say for needles, say in _PLAIN if any(n in e for n in needles)), "it gave an answer we couldn't read")


# About 45 of the lookups are one supplier's online forms, each on its council's own address: when it goes
# down they all do (Granicus, for days from 22 Dec 2026). That's one job, and nobody here can mend it.
GRANICUS = "lookup:granicus"
_GRANICUS = re.compile(r"authapi/|apibroker|achieveforms|achieveservice", re.I)
_OFFLINE = "site-maintenance.achieveservice.com"  # where it points a council's address while it's down


def supplier_down(council: Council, error: str) -> bool:
    """This council's trouble is Granicus's. Some scrapers only say that a browser couldn't open the page,
    so we also look at where the council's own addresses lead."""
    from app.adapters.base import unreachable
    from app.adapters.registry import candidates, hosts

    specs = candidates(council.gss_code, council.name)
    if unreachable(error) and _GRANICUS.search(f"{error} {' '.join(s.url for s in specs)}"):
        return True
    return any(_leads_to(h, _OFFLINE) for s in specs for h in hosts(s))


def _leads_to(host: str, target: str) -> bool:
    try:
        name, others, _ = socket.gethostbyname_ex(host)
    except OSError:
        return False
    return target in (name, *others)


def lookup_failed(db: Session, council: Council, district: str, error: str, supplier: bool | None = None) -> None:
    """district: where somebody met it, or "" when the nightly check did (services/lookup_check.py)."""
    from app.services.schedule import NO_LOOKUP

    if NO_ADDRESS in error and open_jobs(db, "addresses"):
        return  # with no address search there's nothing to ask them with, and that's a job already
    met = [district] if district else []
    if supplier_down(council, error) if supplier is None else supplier:
        known = next((r.diff.get("councils") or {} for r in open_jobs(db, "lookup") if r.scope_id == GRANICUS), {})
        councils = dict(sorted({**known, council.gss_code: council.name}.items(), key=lambda c: c[1]))
        raise_job(db, GRANICUS, "Granicus is down, and councils' lookups with it",
                  [f"{', '.join(councils.values())} so far. It runs the online forms of about 45 councils, so there's nothing "
                   "to mend here. People there are switched on, told their days will follow, and we keep asking. Whoever has just "
                   "joined is a job of their own, to find their days another way."],
                  who=met, councils=councils, raw=error[:300])
        settle(db, f"lookup:{council.gss_code}", "it's the supplier")
        return
    title, said = "lookups are failing", f"Last one: {plain(error)}"
    if NO_LOOKUP in error:
        title, said = "we have no lookup for it", "Nobody has built one"
    raise_job(db, f"lookup:{council.gss_code}", f"{council.name}: {title}",
              [f"{said}. People there are asked to type their bins in."], who=met,
              raw=" ".join(f"{council.adapter or ''} {error}".split())[:300])


def lookups_mended(db: Session) -> None:
    """A council that has answered since it last failed, with nothing failing for a while."""
    for r in open_jobs(db, "lookup"):
        last = _at(r.diff["last"])
        ids = db.scalars(select(Council.id).where(Council.gss_code.in_(
            list(r.diff.get("councils") or [r.scope_id.split(":", 1)[1]])))).all()
        if ids and _now() - last > STILL_FAILING and db.scalar(select(Snapshot.id).where(
                Snapshot.council_id.in_(ids), Snapshot.ok.is_(True), Snapshot.source.in_(("council", "prefetch")),
                Snapshot.fetched_at > last).limit(1)):
            settle(db, r.scope_id, "it's answering again")


def address_search_failed(postcode: str, errors: list[str], refused: bool) -> None:
    """Somebody joining got no list of addresses. One job, however many people it happens to, opened in
    the background so none of them waits for it. Postcode district only."""
    district = (postcode or "").split(" ")[0]
    if get_settings().demo_mode:
        _addresses_job(errors, refused, district)
    else:
        threading.Thread(target=_addresses_job, args=(errors, refused, district), daemon=True).start()


def _addresses_job(errors: list[str], refused: bool, district: str) -> None:
    db = session_factory()()
    try:
        addresses_failed(db, errors, refused, who=[district])
    except Exception:
        log.exception("address search job failed")
        db.rollback()
    finally:
        db.close()


ADDRESS_SERVICES = {"os_places": "Ordnance Survey", "ideal_postcodes": "Ideal Postcodes"}
ADDRESS_HELP = "https://github.com/adnan-atl/binbot/blob/main/docs/running-it.md#address-search"


def addresses_failed(db: Session, errors: list[str], refused: bool, who: list[str] = ()) -> None:
    said = [(ADDRESS_SERVICES.get(name, name), why) for name, _, why in (e.partition(": ") for e in errors)]
    raise_job(db, "addresses:search", "Address search is failing", [
        " ".join(f"{name} says \"{why}\"." for name, why in said) + " People joining type their house number "
        "instead, and a council that needs the exact address can't be looked up from that."
        + (f" It's our account with them: <{ADDRESS_HELP}|what to do>." if refused else "")],
        who=who, needs="adnan" if refused else "claude", raw="; ".join(errors)[:300])


def addresses_mended(db: Session) -> None:
    """Nobody may be joining when it comes back, so we ask. One lookup every 15 minutes, only while it's down."""
    from app.services import geo

    for r in open_jobs(db, "addresses"):
        if _now() - _at(r.diff["last"]) < ASK_AGAIN:
            continue
        said = geo.address_search_says()
        if said:
            r.diff = {**r.diff, "last": _now().isoformat(), "raw": said[:300]}
            db.commit()
            continue
        settle(db, r.scope_id, "it's answering again")
        for held_up in open_jobs(db, "lookup"):  # councils we'd no address to ask with
            if NO_ADDRESS in held_up.diff.get("raw", ""):
                settle(db, held_up.scope_id, "the address search is back")


SPENT = "address_lookup"  # ChangeLog: one row for every address lookup we paid for
PENCE = 4  # about what each one costs
OURS_A_DAY = 50  # what the worker may pay for in a day, about £2, however many people we have


def paid_lookup(provider: str, by: str, postcode: str) -> None:
    """Kept so "where did they all go?" has an answer: the trial's 2,000 ran out on the busiest day we'd
    had, and about half were our own checks."""
    db = session_factory()()
    try:
        db.add(ChangeLog(scope="service", scope_id=postcode, kind=SPENT, diff={"by": by, "from": provider}))
        db.commit()
    except Exception:
        log.exception("an address lookup wasn't counted")
        db.rollback()
    finally:
        db.close()


def may_pay(postcode: str) -> bool:
    """The worker, wanting a street's address list for somebody who's stuck: their council has lost their
    home, or gives the street two sets of days. Once a week a street, and OURS_A_DAY between them all, so
    what we spend goes with the people joining and never with the people we have."""
    db = session_factory()()
    try:
        rows = db.execute(select(ChangeLog.scope_id, ChangeLog.detected_at, ChangeLog.diff).where(
            ChangeLog.kind == SPENT, ChangeLog.detected_at > _now() - timedelta(days=7))).all()
    finally:
        db.close()
    ours = [(pc, at if at.tzinfo else at.replace(tzinfo=timezone.utc)) for pc, at, d in rows if d.get("by") != "api"]
    return all(pc != postcode for pc, _ in ours) and sum(at > _now() - timedelta(hours=24) for _, at in ours) < OURS_A_DAY


def _spent(db: Session, now: datetime) -> tuple[int, int, str]:
    rows = db.scalars(select(ChangeLog.diff).where(ChangeLog.kind == SPENT, ChangeLog.detected_at > now - timedelta(hours=24))).all()
    return len(rows), sum(1 for d in rows if d.get("by") != "api"), f"£{len(rows) * PENCE / 100:.2f}"


def found_line(db: Session, now: datetime) -> str:
    """How many of the people joining got their days without typing them in. On 23 Dec 2026 six of the ten faults
    that Adnan or a resident saw before we did were about joining, and nothing was counting."""
    how = db.scalars(select(User.lookup_source).where(User.created_at > now - timedelta(hours=24),
                                                      User.lookup_source.is_not(None), User.lookup_source != "seed")).all()
    got = sum(1 for x in how if x != "manual")
    return f"_{got} of the {_n(len(how), 'person', 'people')} who gave an address got their bin days ({100 * got // len(how)}%)._" if how else ""


def spent_line(db: Session, now: datetime) -> str:
    n, ours, cost = _spent(db, now)
    return (f"_{_n(n, 'address lookup', 'address lookups')}, about {cost}"
            + (f". {ours} of them {'was' if ours == 1 else 'were'} our own" if ours else "") + "._") if n else ""


def spending(db: Session, now: datetime | None = None) -> None:
    """Far ahead of the people joining means a mistake of ours, or somebody using the search for themselves."""
    now = now or _now()
    n, ours, cost = _spent(db, now)
    joined = db.scalar(select(func.count()).select_from(User).where(User.created_at > now - timedelta(hours=24)))
    if n > 100 and n > 4 * joined:
        raise_job(db, "spend:addresses", "Address lookups are running high", [
            f"{n} in 24 hours, about {cost}, and {_n(joined, 'person', 'people')} joined. {ours} were our own."], needs="adnan")
    else:
        settle(db, "spend:addresses", "back to normal")


def who(user: User) -> str:
    """'…1234 · Elm Road, E8': never the house number."""
    from app.services.inbox import _street

    return f"…{(user.phone_e164 or '')[-4:]} · {_street(user)}"


def run_dry(db: Session, now: datetime | None = None) -> int:
    """A resident with nothing coming up (the watchdog's rule: two weeks, four over Christmas): their
    council's calendar may have stopped. One job a road, off the board when dates turn up again."""
    from app.services import no_days
    from app.services import reminders as R

    today, quiet, joined = _london(now).date(), {}, no_days.people(db)
    until = today + (R.WATCH_DRY_XMAS if R._over_christmas(today, today + R.WATCH_DRY) else R.WATCH_DRY)
    for u in db.scalars(select(User).where(User.status == UserStatus.active, User.phone_e164.is_not(None))):
        if u.property is None or u.id in joined or any(today < d <= until for d in R.effective_collections(db, u)):
            continue
        council = u.property.council.name if u.property.council else "Their council"
        road = hashlib.sha256(u.property.round_key.encode()).hexdigest()[:12]  # the key can hold an address
        quiet.setdefault(f"quiet:{road}", {"title": f"{council}: a calendar has run dry", "who": [], "needs": "claude",
                                           "lines": ["Nothing coming up in the next two weeks."]})["who"].append(who(u))
    sync(db, "quiet", quiet)
    return len(quiet)


def check_everyone(db: Session, today: date | None = None) -> dict:
    """Every hour over Christmas: each resident's calendar against their council's page. A `dates` job is
    only for the council's own dates: someone who told us their day knows better than its website. A `soon`
    job is for whoever has a reminder about to go on a day in doubt, wherever the day came from."""
    from app.services import doubts, xmas_check as C, xmas_lists

    run_dry(db)
    now = _now() if today is None else datetime(today.year, today.month, today.day, 12, tzinfo=timezone.utc)
    today = today or _london().date()
    if not xmas_lists.FROM <= today < C.LAST_DAY:
        sync(db, "dates", {})
        sync(db, "soon", {})
        return {}
    read, found, states, doubted = read_pages(db), {}, {}, []
    for u in db.scalars(select(User).where(User.status == UserStatus.active, User.phone_e164.is_not(None))):
        if u.property is None or u.property.council is None:
            continue
        shows = xmas_lists.shows_its_moves(db, u.property.council)
        c = u.property.council
        bins = C.bins_of(db, u)
        v = C.check(bins, c.gss_code, today, read, shows)
        states[v.state] = states.get(v.state, 0) + 1
        v.about = doubts.not_looked_into(db, u, bins, v.about, today) if v.about else v.about
        if not v.about:
            continue
        doubted.append((u, v))
        if v.state != C.DIFFERS or C.not_the_councils(db, None, today, u):
            continue
        key, title = f"dates:{c.gss_code}", f"{c.name}: its calendar and its Christmas page disagree"
        theirs = C.check(C.only_the_councils(db, u, bins), c.gss_code, today, read, shows)
        if theirs.sure:
            key, title = f"{key}:ours", f"{c.name}: dates we worked out ourselves don't fit its Christmas page"
        job = found.setdefault(key, {"title": title, "lines": [], "who": [], "needs": "claude"})
        job["lines"] = list(dict.fromkeys([*job["lines"], *v.why]))[:6]
        job["who"].append(who(u))
    sync(db, "dates", found)
    for r in open_jobs(db, "soon"):
        if r.scope_id < f"soon:{today.isoformat()}":
            settle(db, r.scope_id, doubts.WENT)
    sync(db, "soon", doubts.soon(db, doubted, now))
    return states


# ---- people who asked to start and aren't on ---------------------------------------------------

def not_started(db: Session, now: datetime) -> list[User]:
    """They finished on the website, gave their number and wrote to us, and they're still not on. Nobody
    should be here for long. Left out: people we've asked "Shall I start your reminders?"."""
    return db.scalars(select(User).where(
        User.status == UserStatus.pending, User.phone_e164.is_not(None), User.property_id.is_not(None),
        User.consent_at.is_not(None), User.wa_step.is_not(None), User.wa_step != "web",
        User.last_active_at > now - timedelta(days=7), User.last_active_at < now - timedelta(minutes=10))
        .order_by(User.last_active_at)).all()


def never_started(db: Session, now: datetime | None = None) -> int:
    found = not_started(db, now or _now())
    sync(db, "stuck", {"stuck:joining": {
        "title": "People who asked to start aren't on", "who": [who(u) for u in found], "needs": "claude",
        "lines": ["They finished joining on the website and wrote to us, and no reminders are booked for them."]}} if found else {})
    return len(found)


# ---- reminders that never arrived --------------------------------------------------------------

UNDELIVERED = "undelivered"  # ChangeLog kind: a failure report we haven't matched to its message yet
ARRIVED = timedelta(hours=1)  # a reminder sent this long ago with no failure report counts as arrived
# Meta's error code -> what it means, and who it needs. Only Adnan can sort out the account.
_WHY = {131026: ("WhatsApp can't reach the number", "claude"),
        131049: ("WhatsApp held it back, to limit how much people are sent", "claude"),
        130472: ("WhatsApp held it back, for a test of its own", "claude"),
        131042: ("there's a problem with paying WhatsApp", "adnan"),
        131031: ("WhatsApp has locked our account", "adnan"),
        368: ("WhatsApp has restricted our account", "adnan")}


def _code(error: str | None) -> int:
    return int((re.match(r"\(#(\d+)\)", error or "") or [0, 0])[1])


def reason(error: str | None) -> str:
    return _WHY.get(_code(error), ("WhatsApp couldn't deliver it", ""))[0]


def note_undelivered(db: Session, message_id: str, error: dict) -> None:
    """WhatsApp says a message it had accepted didn't arrive. Only noted here: the report can come
    before dispatch_due has saved the message's id, so undelivered() matches them up."""
    key = hashlib.sha256(message_id.encode()).hexdigest()  # the id itself can hold the phone number
    if db.scalar(select(ChangeLog.id).where(ChangeLog.kind == UNDELIVERED, ChangeLog.scope_id == key)):
        return
    what, more = error.get("title") or error.get("message") or "no reason given", (error.get("error_data") or {}).get("details")
    db.add(ChangeLog(scope="message", scope_id=key, kind=UNDELIVERED, diff={
        "id": message_id, "error": f"(#{error.get('code', 0)}) {what}{f': {more}' if more else ''}"[:300]}))
    db.commit()


def undelivered(db: Session, now: datetime | None = None) -> int:
    """Mark what didn't arrive as failed, and keep a job for each reason until the people it's about
    get a later reminder. Nothing is sent again. Returns how many people are waiting on one."""
    from app.services.inbox import _aware

    now = now or _now()
    for note in db.scalars(select(ChangeLog).where(ChangeLog.kind == UNDELIVERED)):
        sent = db.scalar(select(Outbox).where(Outbox.provider_message_id == note.diff["id"]))
        if sent is None:
            if now - _aware(note.detected_at) > timedelta(days=1):
                db.delete(note)  # not a message we have: an account deleted since
            continue
        sent.error = sent.error or note.diff["error"]
        r = db.scalar(select(Reminder).where(Reminder.provider_message_id == note.diff["id"]))
        if r is not None and r.status == ReminderStatus.sent and not r.reply:  # they answered it: it arrived
            r.status, r.sent_at = ReminderStatus.failed, None
        db.delete(note)
    db.commit()

    # Gave up sending is also "failed", but has no message id: alert_failed_reminders tells of those
    found, people = {}, set()
    for r in db.scalars(select(Reminder).where(
            Reminder.status == ReminderStatus.failed, Reminder.provider_message_id.is_not(None),
            Reminder.send_at > now - timedelta(days=30)).order_by(Reminder.send_at.desc())):
        user = db.get(User, r.user_id)
        if r.user_id in people or user.status != UserStatus.active or db.scalar(select(Reminder.id).where(
                Reminder.user_id == r.user_id, Reminder.send_at > r.send_at,
                Reminder.status.in_((ReminderStatus.sent, ReminderStatus.done, ReminderStatus.snoozed)),
                Reminder.sent_at < now - ARRIVED).limit(1)):
            continue
        people.add(r.user_id)
        error = db.scalar(select(Outbox.error).where(Outbox.provider_message_id == r.provider_message_id)) or ""
        code = _code(error)
        why, needs = _WHY.get(code, ("WhatsApp couldn't deliver it", "claude"))
        found.setdefault(f"undelivered:{code}", {
            "title": f"Undelivered reminders: {why}", "who": [], "needs": needs, "raw": error,
            "lines": ["WhatsApp took them, then said they didn't arrive. Nothing has been sent again."]})["who"].append(
                f"{who(user)} · for {r.collection_date:%a %-d %b}")
    sync(db, "undelivered", found)
    return len(people)


# ---- people waiting for an answer --------------------------------------------------------------

MISSED = "nobody answered in time"  # WhatsApp takes a free reply for a day after they write


def asked(db: Session, thread: InboxThread, ts: str, family: list[str] = ()) -> None:
    """A resident's message is in the inbox. Claude writes the answer in the thread; then it's Adnan's,
    to tick (drafts). A second message starts that again: the answer has to cover it too.
    family: the postcode districts of the relatives' roads they're waiting for, when that's what they asked."""
    from app.services import inbox

    user = db.scalar(select(User).where(User.phone_e164 == thread.phone_e164))
    name = who(user) if user is not None else f"…{thread.phone_e164[-4:]} · not signed up"
    link = inbox._get("chat.getPermalink", channel=thread.channel, message_ts=thread.thread_ts).get("permalink", "")
    raise_job(db, f"reply:{thread.id}", "Waiting for a relative's bins" if family else "Waiting for an answer",
              ["For " + ", ".join(family)] if family else [], who=[name], link=link, at=ts, told=None, family=list(family))


def answered(db: Session, thread: InboxThread, how: str = "answered") -> bool:
    return settle(db, f"reply:{thread.id}", how)


def family_sent(db: Session, thread: InboxThread | None, district: str) -> None:
    """A relative's list went by itself. Another they asked for, or a question since, is still open."""
    for r in open_jobs(db, "reply"):
        if thread is not None and r.scope_id == f"reply:{thread.id}" and district in r.diff.get("family", []):
            left = [f for f in r.diff["family"] if f != district]
            if left:
                r.diff = {**r.diff, "family": left, "lines": ["For " + ", ".join(left)]}
                db.commit()
            else:
                answered(db, thread)


_NOTE = re.compile(r"\W*note for (the )?team", re.I)  # beside an answer, not one (skill resident-reply)


def drafts(db: Session, now: datetime | None = None) -> None:
    """Has somebody written an answer that only needs a tick? And who did we miss?"""
    from app.services import inbox

    now = now or _now()
    for r in open_jobs(db, "reply"):
        thread = db.get(InboxThread, r.scope_id.split(":", 1)[1])
        user = thread and db.scalar(select(User).where(User.phone_e164 == thread.phone_e164))
        if user is None:
            settle(db, r.scope_id, "they've left")
        elif now - (inbox._aware(user.last_inbound_at) or now) > inbox.WINDOW:
            settle(db, r.scope_id, MISSED)
        elif r.diff["needs"] == "claude":
            said = inbox._get("conversations.replies", channel=thread.channel, ts=thread.thread_ts, limit=100)
            if any(float(m["ts"]) > float(r.diff["at"]) and not inbox.ours(m) and (m.get("text") or m.get("files"))
                   and not _NOTE.match(m.get("text") or "")
                   for m in said.get("messages") or []):
                r.diff = {**r.diff, "needs": "adnan"}
                db.commit()


_seen: set = set()  # the replies as they were when the board was last brought up to date


def replies(db: Session, now: datetime | None = None) -> int:
    """The worker, every 30 seconds: somebody is waiting. Wake Claude to write the answer, say it's ready
    the moment it is, and say so if nobody has written one. Returns how many are waiting."""
    global _seen
    now = now or _now()
    drafts(db, now)
    rows = open_jobs(db, "reply")
    seen = {(r.scope_id, r.diff["needs"], r.diff["at"]) for r in rows}
    if seen != _seen:  # the board first: it's what Claude reads
        show_board(db, now)
        _seen = seen
    waiting = [r for r in open_jobs(db, "reply") if r.diff["needs"] == "claude"]
    new = [r for r in waiting if r.diff.get("woken_for") != r.diff["at"] and now - _at(r.diff["last"]) >= QUIET
           and not (r.diff.get("tried") and now - _at(r.diff["tried"]) < WAKE_AGAIN)]
    if new and can_wake(now):
        woke = wake_claude(db, new)
        for r in new:
            r.diff = {**r.diff, **({"woken_for": r.diff["at"], "woken": now.isoformat()} if woke else {"tried": now.isoformat()})}
        db.commit()
    if 7 <= _london(now).hour < 22:
        _too_long(db, waiting, now)
    return len(waiting)


def _too_long(db: Session, waiting: list[ChangeLog], now: datetime) -> None:
    """Nobody has written them an answer, Claude included: once, with Adnan's name on it."""
    from app.services import inbox

    s = get_settings()
    late = [r for r in waiting if r.diff.get("late_for") != r.diff["at"]
            and now - _at(r.diff["woken"] if r.diff.get("woken_for") == r.diff["at"] else r.diff["last"]) > TOO_LONG]
    if not late or not inbox.enabled() or not s.slack_alerts_channel:
        return
    if inbox._api("chat.postMessage", channel=s.slack_alerts_channel, unfurl_links=False, text="\n".join([
            f"*{_n(len(late), 'person is', 'people are')} still waiting, and nobody has written an answer* {s.slack_alert_mention}".rstrip(),
            *(f"• {_links([r])}" for r in late)])).get("ok"):
        for r in late:
            r.diff = {**r.diff, "late_for": r.diff["at"]}
        db.commit()


# ---- pages read since the last deploy ----------------------------------------------------------

def read_pages(db: Session) -> dict[str, dict]:
    """{council code: entry}, for councils that weren't in app/data/christmas at the last deploy. Only
    ever used to check a calendar (xmas_check.py): what's in here can let a list go out, it can't
    change a date."""
    rows = db.scalars(select(ChangeLog).where(ChangeLog.kind == PAGE, ChangeLog.scope == "council")
                      .order_by(ChangeLog.detected_at))
    return {r.scope_id: r.diff for r in rows}


def add_page(db: Session, entry: dict) -> str:
    """Keep a page Claude has read. Returns what's wrong with it, or nothing."""
    wrong = holidays.unsound(entry)
    if wrong:
        return wrong
    if read_pages(db).get(entry["code"]) != entry:
        db.add(ChangeLog(scope="council", scope_id=entry["code"], kind=PAGE, diff=entry))
        db.commit()
        settle(db, f"page:{entry['code']}", "its page has been read")
    return ""


# ---- the board ---------------------------------------------------------------------------------

def _since(at: datetime, now: datetime) -> str:
    t, today = _london(at), _london(now).date()
    return f"since {t:%H:%M}" if t.date() == today else f"since {t:%a %H:%M}"


def _line(r: ChangeLog, now: datetime) -> str:
    d, at = r.diff, r.detected_at if r.detected_at.tzinfo else r.detected_at.replace(tzinfo=timezone.utc)
    people, more = len(d.get("who", [])), len(d.get("lines", [])) - 1
    due = f"first one goes {_london(_at(d['due'])):%a %H:%M}" if d.get("due") else ""
    tail = ", ".join(x for x in (due, _n(people, "person", "people") if people else "", _since(at, now)) if x)
    return " ".join(x for x in (f"• *{d['title']}*.", *d.get("lines", [])[:1], f"(And {more} more like it.)" if more > 0 else "", f"_{tail}_") if x)


def _links(rows: list[ChangeLog]) -> str:
    return ", ".join(f"<{r.diff['link']}|{r.diff['who'][-1]}>" if r.diff.get("link") else r.diff["who"][-1] for r in rows)


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def board(db: Session, now: datetime | None = None) -> str:
    """The day in one message: what needs Adnan, what Claude is on, what's been sorted."""
    from app.services import doubts, xmas_lists

    now = now or _now()
    jobs = open_jobs(db)
    replies = [r for r in jobs if r.scope_id.startswith("reply:")]
    his, mine = ([r for r in jobs if r not in replies and (r.diff.get("needs") == "adnan") is x] for x in (True, False))
    ready, waiting = ([r for r in replies if (r.diff.get("needs") == "adnan") is x] for x in (True, False))
    day_ago = now - timedelta(hours=24)
    done = [r for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == JOB, ChangeLog.detected_at > now - timedelta(days=30))
                                  .order_by(ChangeLog.detected_at)) if r.diff.get("closed") and _at(r.diff["closed"]) > day_ago]
    missed, went = ([r for r in done if r.diff.get("how") == x] for x in (MISSED, doubts.WENT))
    sorted_, wrote = [r for r in done if r not in missed + went and not r.scope_id.startswith("reply:")], \
        [r for r in done if r not in missed and r.scope_id.startswith("reply:")]
    out = [f"*{get_settings().brand_name} today* · {_london(now):%a %-d %b}, as of {_london(now):%H:%M}", ""]
    if his or ready:
        out += [":raising_hand: *Needs you*", *(_line(r, now) for r in his)]
        out += [f"• *{_n(len(ready), 'reply', 'replies')} to tick*: {_links(ready)}"] if ready else []
    else:
        out.append(":white_check_mark: *Nothing needs you.*")
    out.append("")
    if mine or waiting:
        out.append(f":mag: *Claude is on* ({len(mine) + len(waiting)})")
        out += [f"• *{_n(len(waiting), 'person', 'people')} waiting for an answer*: {_links(waiting)}"] if waiting else []
        out += [_line(r, now) for r in mine[:SHOWN]] + ([f"_and {len(mine) - SHOWN} more_"] if len(mine) > SHOWN else []) + [""]
    if missed:
        out += [f":hourglass: *Never got an answer* (WhatsApp stops after a day): {_links(missed)}", ""]
    if went:
        out += [":grey_question: *Went out with nobody sure of the day*: " + ", ".join(r.diff["title"].split(" for ")[0] for r in went), ""]
    if sorted_ or wrote:
        said = list(dict.fromkeys(r.diff["title"].split(":")[0] for r in sorted_))[-6:] + ([_n(len(wrote), "message answered", "messages answered")] if wrote else [])
        out += [":ballot_box_with_check: *Sorted in the last 24 hours*: " + ", ".join(said), ""]
    small = [line for line in (xmas_lists.today_line(db, now), found_line(db, now), spent_line(db, now)) if line]
    return "\n".join(out + small).rstrip()


def details(db: Session) -> str:
    """The first reply under the board: everything known about each job, for whoever picks it up. It
    means Claude can work from Slack alone when it can't get to the server."""
    out = []
    for r in open_jobs(db):
        d = r.diff
        out.append("\n".join([f"`{r.scope_id}` {d['title']}" + (f" · <{d['link']}|thread>" if d.get("link") else ""),
                              *d.get("lines", []), *(f"• {w}" for w in d.get("who", [])),
                              *([f"`{d['raw']}`"] if d.get("raw") else [])]))
    text = "\n\n".join(out)
    return text if len(text) <= SLACK_EDIT else text[:SLACK_EDIT - 80].rsplit("\n\n", 1)[0] + "\n\n…and more: write `ops board` in this thread."


_board = threading.Lock()  # tend and replies both keep it: two at once would post two


def show_board(db: Session, now: datetime | None = None) -> None:
    with _board:
        db.commit()
        db.expire_all()  # what the other one has just written
        _show_board(db, now)


def _show_board(db: Session, now: datetime | None) -> None:
    """One post a day in the inbox, from 7am, edited as things change, with the details in its thread.
    An edit doesn't ping anyone; what needs Adnan is also said once in a post of its own."""
    from app.services import inbox

    if not inbox.enabled() or not get_settings().jobs_board:
        return
    now = now or _now()
    day = (_london(now) - timedelta(hours=7)).date().isoformat()
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == BOARD, ChangeLog.scope_id == day))
    if row is None:
        row = ChangeLog(scope="job", scope_id=day, kind=BOARD, diff={"channel": get_settings().slack_inbox_channel})
        db.add(row)
    text, more = board(db, now)[:SLACK_EDIT], details(db)
    same = lambda t: t.split("\n", 1)[-1]  # the first line only says the time

    def put(ts_key: str, text_key: str, said: str, **where) -> None:
        d = row.diff
        got = inbox._api("chat.update", channel=d["channel"], ts=d[ts_key], text=said) if d.get(ts_key) else \
            inbox._api("chat.postMessage", channel=d["channel"], text=said, unfurl_links=False, unfurl_media=False, **where)
        if got.get("ok"):
            row.diff = {**d, text_key: said, **({} if d.get(ts_key) else {"channel": got["channel"], ts_key: got["ts"]})}

    if same(row.diff.get("text", "")) != same(text):
        put("ts", "text", text)
    if row.diff.get("ts") and row.diff.get("more", "") != (more or "Nothing open."):
        if more or row.diff.get("more"):  # nothing to say until there's been a job today
            put("more_ts", "more", more or "Nothing open.", thread_ts=row.diff["ts"])
    if 7 <= _london(now).hour < 22:
        _tell(db, [r for r in open_jobs(db) if r.diff.get("needs") == "adnan" and not r.diff.get("told")], now)
    db.commit()


def _tell(db: Session, rows: list[ChangeLog], now: datetime) -> None:
    """Tag Adnan, once each. Replies that are ready go in one post, however many there are."""
    from app.services import inbox

    s = get_settings()
    replies = [r for r in rows if r.scope_id.startswith("reply:")]
    for group in [*([r] for r in rows if r not in replies), *([replies] if replies else [])]:
        d = group[0].diff
        if group is replies:
            lines = [f"*{_n(len(replies), 'reply is', 'replies are')} ready to go* {s.slack_alert_mention}".rstrip(),
                     *(f"• {_links([r])}" for r in replies), "_✅ the reply in the thread and it's sent._"]
        else:
            lines = [f"*{d['title']}* {s.slack_alert_mention}".rstrip(), *d.get("lines", []),
                     *(f"• {w}" for w in d.get("who", [])[:10])]
        if inbox._api("chat.postMessage", channel=s.slack_alerts_channel, text="\n".join(lines), unfurl_links=False).get("ok"):
            for r in group:
                r.diff = {**r.diff, "told": now.isoformat()}


# ---- waking Claude -----------------------------------------------------------------------------

def can_wake(now: datetime) -> bool:
    """Off until the task's address and token are set. At night an answer would only wait for a tick, so
    whoever writes then is picked up at seven."""
    s = get_settings()
    return bool(s.claude_fire_url and s.claude_fire_token) and 7 <= _london(now).hour < 23


def wake_claude(db: Session, waiting: list[ChangeLog], about: str = "Waiting for an answer", lines: list[str] = ()) -> bool:
    """Start Claude's scheduled task "Answer a resident" now: a run of its own for whoever has just written
    (CLAUDE_FIRE_URL, CLAUDE_FIRE_TOKEN; up to 30 an hour). What we send is who, by their last four digits,
    and where in Slack: nothing a resident wrote goes with it. The same task looks for bin days, when that's
    what it's about (services/no_days.py). Other jobs wait for the next look."""
    s = get_settings()
    who_ = lines or [f"{r.diff['who'][-1].split(' ')[0]} {r.diff.get('link', '')}".strip() for r in waiting]
    headers = {"Authorization": f"Bearer {s.claude_fire_token}", "anthropic-version": "2023-06-01",
               "anthropic-beta": s.claude_fire_beta}
    try:
        r = httpx.post(s.claude_fire_url, timeout=10, json={"text": f"{about}:\n" + "\n".join(who_)}, headers=headers)
        if r.status_code == 400 and not lines:  # it may not take a text with it: the board says who's waiting too
            r = httpx.post(s.claude_fire_url, timeout=10, json={}, headers=headers)
        ok, said = r.status_code < 300, str(r.status_code)
    except httpx.HTTPError as e:
        ok, said = False, type(e).__name__
    if not ok:
        log.warning("waking Claude didn't work (%s); trying again in a few minutes", said)
        return False
    db.add(ChangeLog(scope="job", scope_id="claude", kind="claude_woken", diff={"for": [r.scope_id for r in waiting]}))
    db.commit()
    return True


# ---- every few minutes -------------------------------------------------------------------------

def tend(db: Session) -> dict:
    """The worker, every 5 minutes: let go of lists whose dates now agree, see which answers are
    written, close what's mended, and bring the board up to date."""
    from app.services import xmas_lists

    stats = xmas_lists.release(db)
    drafts(db)
    lookups_mended(db)
    addresses_mended(db)
    spending(db)
    undelivered(db)
    never_started(db)
    show_board(db)
    return stats
