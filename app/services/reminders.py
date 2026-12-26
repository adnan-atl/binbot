"""
Layer 3: reminders = council events + user overrides + user preferences.
Rebuilt from scratch for a user whenever any input changes (idempotent).
"""
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    BINFLUENCER_AT,
    BinType,
    Referral,
    ChangeLog,
    CollectionEvent,
    Outbox,
    Reminder,
    ReminderMode,
    ReminderStatus,
    User,
    UserBinSetting,
    UserStatus,
)
from app.services import analytics, unasked
from app.services.normalize import bin_tag, describe_rule, is_daily
from app.providers.messaging import get_provider, send_contact, send_message, send_reply, send_template_batch, uses_template

_CATEGORY_NAMES = {
    "recycling": "Recycling", "general": "General waste", "food": "Food waste",
    "garden": "Garden", "glass": "Glass", "paper": "Paper and card", "other": "Bin",
}

log = logging.getLogger(__name__)


def effective_collections(db: Session, user: User) -> dict[date, list[dict]]:
    """Dates -> bins, after applying the user's enable/disable and manual rules."""
    today = date.today()
    horizon = get_settings().horizon_days
    out: dict[date, list[dict]] = {}
    settings = db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id)).all()
    enabled_cats = {s.category.value for s in settings if s.enabled}
    for s in settings:
        if not s.enabled:
            continue
        colour, colours = s.colour, []
        if not colour and s.bin_type_id and not s.override_rule:
            from app.services.schedule import known_colour, recycling_containers

            bt = db.get(BinType, s.bin_type_id)
            rk = user.property.round_key if user.property else None
            colour = known_colour(db, bt, rk) if bt else None
            parts = recycling_containers(db, bt, rk, enabled_cats) if bt else []
            if parts:  # several recycling containers: name them all, not one colour
                colour, colours = None, [c for c, _ in parts]
        bin_info = {"label": s.label, "category": s.category.value, "setting_id": s.id,
                    "colour": colour, "colours": colours}
        if s.override_rule:
            from app.services.schedule import resident_dates

            dates = resident_dates(db, user.property, s, today, horizon)
        elif s.bin_type_id and user.property:
            dates = db.scalars(
                select(CollectionEvent.date).where(
                    CollectionEvent.round_key == user.property.round_key,
                    CollectionEvent.bin_type_id == s.bin_type_id,
                    CollectionEvent.date >= today,
                )
            ).all()
        else:
            dates = []
        if is_daily(describe_rule(list(dates))["days"]):
            continue  # collected (nearly) every day: a reminder every evening would be noise
        for d in dates:
            out.setdefault(d, []).append(bin_info)
    return dict(sorted(out.items()))


def send_at_for(user: User, collection: date) -> datetime:
    tz = ZoneInfo(user.timezone or "Europe/London")
    hh, mm = (int(x) for x in user.reminder_time.split(":"))
    day = collection - timedelta(days=1) if user.reminder_mode == ReminderMode.night_before else collection
    return datetime.combine(day, time(hh, mm), tzinfo=tz)


def rebuild_reminders(db: Session, user: User) -> int:
    """Drop unsent reminders for the user and recreate from current data. Returns count."""
    retrying = set()
    for r in db.scalars(
        select(Reminder).where(Reminder.user_id == user.id,
                               Reminder.status == ReminderStatus.scheduled)
    ):
        if r.attempts and user.status == UserStatus.active:
            retrying.add(r.collection_date)  # mid-retry: keep it, or it'd be dropped as past
            continue
        db.delete(r)
    db.flush()
    if user.status != UserStatus.active or not user.phone_e164:
        return 0
    n = 0
    now_ = datetime.now(ZoneInfo(user.timezone or "Europe/London"))
    for d, bins in effective_collections(db, user).items():
        send_at = send_at_for(user, d)
        if send_at < now_ or d in retrying:
            continue
        db.add(Reminder(user_id=user.id, collection_date=d, send_at=send_at, bins=_booked_as(bins)))
        n += 1
    db.flush()
    return n


_top_up_lock = threading.Lock()  # the :20 job and the refresh job's top-up never overlap


def top_up_reminders(db: Session) -> int:
    with _top_up_lock:
        return _top_up(db)


SETTLED = timedelta(minutes=10)  # a reminder due sooner than this is left to the dispatcher


def _top_up(db: Session) -> int:
    """Hourly safety net: what's booked has to match the calendar. Calendars change after sign-up
    (a council publishing further ahead or moving a day, a pattern projected forward, a
    neighbour's calendar filling a gap) and not every path rebuilds reminders. Books any
    collection a resident has no reminder for, and puts right one that no longer says what the
    calendar says. Never touches one that's due or being retried, so it can't race the
    dispatcher. Returns how many it booked."""
    added = put_right = 0
    users = db.scalars(select(User).where(User.status == UserStatus.active,
                                          User.phone_e164.is_not(None))).all()
    for user in users:
        rows = db.scalars(select(Reminder).where(Reminder.user_id == user.id)).all()
        have = {r.collection_date for r in rows}
        now_ = datetime.now(ZoneInfo(user.timezone or "Europe/London"))
        calendar = effective_collections(db, user)
        put_right += _put_right(db, user, rows, calendar, now_)
        for d, bins in calendar.items():
            if d in have:
                continue
            send_at = send_at_for(user, d)
            if send_at < now_:
                continue
            db.add(Reminder(user_id=user.id, collection_date=d, send_at=send_at, bins=_booked_as(bins)))
            added += 1
    db.commit()
    if added or put_right:
        log.info("top_up_reminders: booked %d missing reminders, put %d right", added, put_right)
    return added


def _booked_as(bins: list[dict]) -> list[dict]:
    """A day's bins as a Reminder keeps them."""
    return [{"label": b["label"], "category": b["category"], "colour": b.get("colour"),
             "colours": b.get("colours") or []} for b in bins]


def _put_right(db: Session, user: User, rows: list[Reminder], calendar: dict[date, list[dict]],
               now_: datetime) -> int:
    """Booked reminders that don't say what the calendar does now. The 4:15 health check changes
    a round's dates without rebuilding anyone's reminders, so in Dec 2026 a home in Brighton was
    reminded on Sunday for Monday's early collection and again on Monday for the usual Tuesday,
    and one in Camden had two bins missing from a reminder. Returns how many it changed."""
    dates: dict[str, set[date]] = {}
    for d, bins in calendar.items():
        for b in bins:
            dates.setdefault(b["label"], set()).add(d)
    booked: dict[str, set[date]] = {}
    for r in rows:
        for b in r.bins:
            booked.setdefault(b["label"], set()).add(r.collection_date)
    on = set(db.scalars(select(UserBinSetting.label).where(UserBinSetting.user_id == user.id,
                                                           UserBinSetting.enabled.is_(True))))
    # Days a bin is booked for that the calendar doesn't give. Moved, if there's a new date within
    # the week; not collected, if the calendar goes past it. If it just stops short, the booking
    # stays: a council's page listing less than it did isn't the same as nobody coming.
    stays: set[tuple[str, date]] = set()
    for label in on & booked.keys():
        known = dates.get(label, set())
        new = sorted(known - booked[label])
        for d in sorted(booked[label] - known):
            if d < now_.date():
                continue
            to = next((c for c in new if abs((c - d).days) <= 6), None)
            if to:
                new.remove(to)
            elif not any(c > d for c in known):
                stays.add((label, d))
    n = 0
    for r in rows:
        if (r.status != ReminderStatus.scheduled or r.attempts
                or send_at_for(user, r.collection_date) <= now_ + SETTLED):
            continue
        bins = _booked_as(calendar.get(r.collection_date, []))
        bins += [b for b in r.bins if (b["label"], r.collection_date) in stays]
        if sorted(b["label"] for b in bins) == sorted(b["label"] for b in r.bins):
            continue
        if bins:
            r.bins = bins
        else:
            db.delete(r)
        n += 1
    return n


WATCH_AHEAD = timedelta(days=2)     # a collection this close must have a reminder booked
WATCH_LATE = timedelta(minutes=15)  # a booked reminder this far past its time should have gone
WATCH_DRY = timedelta(days=14)      # nobody's bins go two weeks without a collection...
WATCH_DRY_XMAS = timedelta(days=28)  # ...except at Christmas (Glasgow skips a whole round: 17 days)
_watch_last: dict[str, datetime] = {}


def _over_christmas(start: date, end: date) -> bool:
    """Does the stretch include any day from Christmas Day to 2 January?"""
    return any(start <= date(y, 12, 25) + timedelta(days=n) <= end
               for y in (start.year - 1, start.year) for n in range(9))


def reminder_watchdog(db: Session, now_utc: datetime | None = None, alert: bool = True) -> dict:
    """Hourly, after the top-up: checks the promise end to end and tags the team if any of it
    is broken. Gaps: a collection in the next 2 days with no reminder. Stuck: a reminder past
    its time that was never sent (worker down). Dry: an active resident with no collections
    at all in the next 2 weeks, 4 over Christmas (their calendar stopped updating). Same problem alerted at most
    every 6 hours, a new problem straight away. Returns what it found."""
    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=ZoneInfo("UTC"))
    gaps, dry = [], []
    for user in db.scalars(select(User).where(User.status == UserStatus.active,
                                              User.phone_e164.is_not(None))):
        have = set(db.scalars(select(Reminder.collection_date).where(Reminder.user_id == user.id)))
        upcoming = [d for d in effective_collections(db, user)
                    if send_at_for(user, d) >= now_utc.astimezone(ZoneInfo(user.timezone or "Europe/London"))]
        today = now_utc.astimezone(ZoneInfo(user.timezone or "Europe/London")).date()
        ahead = WATCH_DRY_XMAS if _over_christmas(today, today + WATCH_DRY) else WATCH_DRY
        if not [d for d in upcoming if d <= today + ahead] and user.property is not None:
            dry.append(user)
        for d in upcoming:
            if d not in have and send_at_for(user, d) <= now_utc + WATCH_AHEAD:
                gaps.append((user, d))
    stuck = db.scalars(select(Reminder).where(Reminder.status == ReminderStatus.scheduled,
                                              Reminder.send_at < now_utc - WATCH_LATE,
                                              Reminder.send_at > now_utc - timedelta(days=1))).all()
    found = {"gaps": len(gaps), "stuck": len(stuck), "dry": len(dry)}
    key = f"{sorted((u.id, d) for u, d in gaps)}|{sorted(r.id for r in stuck)}|{sorted(u.id for u in dry)}"
    last = _watch_last.get(key)
    if alert and (gaps or stuck or dry) and (last is None or now_utc - last > timedelta(hours=6)):
        _watch_last.clear()
        _watch_last[key] = now_utc
        from app.services import inbox

        inbox.alert_reminder_watchdog(db, gaps, stuck, dry)
    if gaps or stuck:
        log.warning("reminder_watchdog: %s", found)
    return found


# ---- referrals: credit on activation, news with the next reminder -------------------------------

def credit_referral(db: Session, user: User) -> None:
    """The friend now gets reminders, so they count for whoever invited them (once). Called when
    reminders go on: a sign-up that never finishes doesn't count."""
    ref_id = user.referred_by_id
    if not ref_id or ref_id == user.id or not db.get(User, ref_id):
        return
    if db.scalar(select(Referral.id).where(Referral.referrer_id == ref_id,
                                           Referral.referred_id == user.id)):
        return
    db.add(Referral(referrer_id=ref_id, referred_id=user.id))
    db.flush()
    analytics.track(ref_id, "referral_credited")
    total = db.scalar(select(func.count()).select_from(Referral)
                      .where(Referral.referrer_id == ref_id)) or 0
    if total == BINFLUENCER_AT:  # credited one at a time, so this is the moment they cross it
        from app.services import inbox

        try:
            inbox.alert_binfluencer(db, db.get(User, ref_id), total)
        except Exception:  # a Slack hiccup must never block a sign-up
            log.exception("binfluencer alert failed")


def referral_news(db: Session, user: User) -> tuple[str, list[Referral]] | None:
    """One line about everyone who joined with the user's link since they were last told, or
    None. Batched on purpose: it rides on the next reminder, never a message of its own."""
    rows = db.scalars(select(Referral).where(Referral.referrer_id == user.id,
                                             Referral.announced_at.is_(None))).all()
    if not rows:
        return None
    total = db.scalar(select(func.count()).select_from(Referral)
                      .where(Referral.referrer_id == user.id)) or 0
    n = len(rows)
    who = "A neighbour" if n == 1 else f"{n} neighbours"
    line = f"\U0001F389 {who} joined with your link."
    if total < BINFLUENCER_AT:
        left = BINFLUENCER_AT - total
        line += f" {left} more and you're officially a Binfluencer."
    elif total - n < BINFLUENCER_AT:  # this batch took them to it
        line += f" That's {total}: you're officially a Binfluencer!"
    else:
        line += f" That's {total} neighbours so far."
    return line, rows


def _mark_announced(rows: list[Referral], when: datetime) -> None:
    for row in rows:
        row.announced_at = when


def render_reminder(user: User, r: Reminder) -> str:
    names = [bin_tag(b) for b in r.bins]
    when = "tomorrow" if user.reminder_mode == ReminderMode.night_before else "today"
    if len(names) == 1:
        head = f"{names[0]} goes out {when}"
    else:
        head = f"{', '.join(names[:-1])} and {names[-1]} go out {when}"
    day = r.collection_date.strftime("%a %-d %b")
    return (f"{head} ({day}).\nReply DONE when it's out, SNOOZE for a nudge later, or WRONG if "
            f"that's not your bin day. STOP to stop.")


last_errors = 0  # failed sends in the latest dispatch_due run, retries included (the heartbeat)


# Reminders are sent this many at a time (about a second's worth), and written down after each lot, so
# whatever stops the worker part-way can't have the whole evening's go out twice.
LOT = 50


def dispatch_due(db: Session, now_utc: datetime | None = None) -> int:
    """Send every reminder whose time has come. Run every minute by the worker. The sends go out
    in parallel (send_template_batch), so a few thousand people on the same time all get theirs
    within a minute or two. Referral news rides along when it can (referral_news)."""
    global last_errors
    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    due = db.scalars(
        select(Reminder.id).where(Reminder.status == ReminderStatus.scheduled,
                                  Reminder.send_at <= now_utc).order_by(Reminder.send_at, Reminder.id)
    ).all()
    last_errors, sent, gave_up, broke = 0, 0, [], None
    for i in range(0, len(due), LOT):
        try:
            # Read again, not kept from above: somebody may have stopped while the lots before went out
            lot = db.scalars(select(Reminder).where(Reminder.id.in_(due[i:i + LOT]),
                                                    Reminder.status == ReminderStatus.scheduled)
                             .execution_options(populate_existing=True)).all()
            went, failed = _send_lot(db, lot, now_utc)
        except Exception as e:  # one lot going wrong doesn't cost the others theirs
            db.rollback()
            broke = broke or e
            continue
        sent += went
        gave_up += failed
    if gave_up:
        from app.services import inbox

        inbox.alert_failed_reminders(db, gave_up)
    if broke:
        raise broke  # the log and the heartbeat hear about it (workers/monitor.dispatch)
    return sent


def _send_lot(db: Session, due: list[Reminder], now_utc: datetime) -> tuple[int, list]:
    """How many went, and the ones given up on with why."""
    global last_errors
    s = get_settings()
    news_template = s.meta_reminder_news_template if uses_template(s.meta_reminder_news_template) else ""
    free_text = not uses_template(s.meta_reminder_template)
    plain, with_news, gave_up = [], [], []  # (reminder, job, news rows)
    for r in due:
        user = db.get(User, r.user_id, populate_existing=True)
        if user.status != UserStatus.active:
            r.status = ReminderStatus.cancelled
            continue
        if (r.attempts or 0) > len(RETRY_AFTER_MINUTES):  # started that often and never written down as sent
            r.status = ReminderStatus.failed
            gave_up.append((r, "The worker stopped part-way through sending it, three times"))
            continue
        # Counted as a try before it goes, not after. If the database can't be written to (a full disk),
        # this fails and nothing is sent, instead of the same reminder going again every minute.
        r.attempts = (r.attempts or 0) + 1
        when = "tomorrow" if user.reminder_mode == ReminderMode.night_before else "today"
        params = [_join([bin_tag(b) for b in r.bins]), when, r.collection_date.strftime("%a %-d %b")]
        body = render_reminder(user, r)
        news = referral_news(db, user) if (news_template or free_text) else None
        if news:
            with_news.append((r, (user.phone_e164, params + [news[0]], f"{body}\n\n{news[0]}"), news[1]))
        else:
            plain.append((r, (user.phone_e164, params, body), None))
    db.commit()
    rows = send_template_batch(db, s.meta_reminder_template, [j for _, j, _ in plain],
                               kind="reminder", buttons=True)
    if with_news:
        rows += send_template_batch(db, news_template or s.meta_reminder_template,
                                    [j for _, j, _ in with_news], kind="reminder", buttons=True)
    sent = 0
    last_errors += sum(1 for row in rows if row.error)
    for (r, _, news_rows), row in zip(plain + with_news, rows):
        if row.error:
            retry_at = _retry_at(db.get(User, r.user_id), r, now_utc)
            if retry_at:  # try again shortly: a blip at Meta, a template mid-review
                r.send_at = retry_at
            else:
                r.status = ReminderStatus.failed
                gave_up.append((r, row.error))
                analytics.track(r.user_id, "reminder_failed")
        else:
            r.status = ReminderStatus.sent
            r.sent_at = now_utc
            r.attempts -= 1  # it's kept as how many failed, and this one didn't
            r.provider_message_id = row.provider_message_id
            db.get(User, r.user_id).last_active_at = now_utc  # a reminder that reaches them is use
            if news_rows:
                _mark_announced(news_rows, now_utc)
            sent += 1
            u = db.get(User, r.user_id)
            analytics.track(u, "reminder_sent", bins=len(r.bins or []), mode=u.reminder_mode.value,
                            time=u.reminder_time, retried=bool(r.attempts),
                            with_news=bool(news_rows))
    db.commit()
    return sent, gave_up


# A failed reminder is tried again this many minutes after each failure, then given up on.
RETRY_AFTER_MINUTES = (10, 30)
# ...but never once it's too late to be useful: the collection day's morning.
RETRY_UNTIL = time(8, 0)


def _retry_at(user: User, r: Reminder, now_utc: datetime) -> datetime | None:
    """When to try a failed reminder again, or None to give up (out of tries, or too late)."""
    if r.attempts > len(RETRY_AFTER_MINUTES):
        return None
    if now_utc.tzinfo is None:  # SQLite hands back naive UTC
        now_utc = now_utc.replace(tzinfo=ZoneInfo("UTC"))
    at = now_utc + timedelta(minutes=RETRY_AFTER_MINUTES[r.attempts - 1])
    tz = ZoneInfo(user.timezone or "Europe/London")
    if at > datetime.combine(r.collection_date, RETRY_UNTIL, tz):
        return None
    return at


# ---- "share with neighbours": once, when they tap Done on their first reminder ------------------

def share_link(user: User) -> str:
    """binjamin.uk/r/<code>: counts the tap and opens the website with the referral saved
    (app/main.py). Every share, WhatsApp or website, sends people here: the site shows who
    Binjamin is, and sign-ups through it are credited to whoever shared."""
    return f"{get_settings().public_base_url.rstrip('/')}/r/{user.referral_code}"


def share_message(user: User) -> str:
    """The message people forward to neighbours or their street's group chat. Sent on its own,
    so forwarding it carries nothing else; the link shows a preview with Binjamin's picture.
    Same words as the website's share screen."""
    s = get_settings()
    return (f"\U0001F3A9 Thought you might like this little gem!\n\n{s.brand_name} is a free WhatsApp "
            f"assistant that reminds you which bin to put out the night before collection. Keeps "
            f"track of your council's schedule, so you don't have to.\n\nTakes a minute to set up: "
            f"{share_link(user)}")


# ---- Christmas share test (Claude project doc christmas-share-test.md) --------------------------
# 18 Dec - 3 Jan, on the reply to Done: half of residents (fixed by id) get, once, a prompt and a
# post with their council's holiday changes to paste into a group chat; everyone gets a festive
# sign-off as the closing message. The arm is kept as a ChangeLog row (kind XMAS_KIND), which the
# nightly report reads. The post is just the information: no pitch, no link.
XMAS_FROM, XMAS_TO, XMAS_DAY = date(2026, 12, 18), date(2027, 1, 3), date(2026, 12, 25)
XMAS_KIND = "xmas_share"


def xmas_on(today: date) -> bool:
    return XMAS_FROM <= today <= XMAS_TO


def xmas_signoff(today: date) -> str:
    when = "Christmas" if today <= XMAS_DAY else "the holidays"
    return f"Enjoy {when}, I've got the bin days covered \U0001F384"


def _xmas_arm(db: Session, user: User) -> ChangeLog:
    """The resident's ChangeLog row for the test, made on first use. diff: arm (fixed per resident),
    segment ('family' if they joined through someone's link and someone else at their postcode
    uses Binjamin, otherwise 'street') and sent (the prompt has gone)."""
    row = db.scalar(select(ChangeLog).where(ChangeLog.kind == XMAS_KIND, ChangeLog.scope == "user",
                                            ChangeLog.scope_id == user.id))
    if row is not None:
        return row
    import hashlib

    arm = "prompt" if int(hashlib.sha1(user.id.encode()).hexdigest(), 16) % 2 == 0 else "control"
    neighbours = 0
    if user.property is not None:
        neighbours = db.scalar(select(func.count()).select_from(User).where(
            User.id != user.id, User.status == UserStatus.active,
            User.property.has(postcode=user.property.postcode))) or 0
    segment = "family" if user.referred_by_id and neighbours else "street"
    row = ChangeLog(scope="user", scope_id=user.id, kind=XMAS_KIND, diff={"arm": arm, "segment": segment})
    db.add(row)
    db.flush()
    return row


def xmas_moves(db: Session, user: User) -> list[tuple[date, date]]:
    """Their round's holiday moves (usual date -> new date), mid-Dec to mid-Jan."""
    rk = user.property.round_key if user.property else None
    if not rk:
        return []
    rows = db.scalars(select(CollectionEvent).where(
        CollectionEvent.round_key == rk, CollectionEvent.moved_from.is_not(None),
        CollectionEvent.moved_from >= date(2026, 12, 14), CollectionEvent.moved_from <= date(2027, 1, 15)))
    return sorted({(r.moved_from, r.date) for r in rows})


def xmas_prompt(segment: str, today: date) -> str:
    word = "Christmas" if today <= XMAS_DAY else "holiday"
    if segment == "family":
        missed = "missed Christmas bins" if today <= XMAS_DAY else "missed bins over the holidays"
        return (f"Your street's sorted \U0001F64C If you'd like to save your family group chat from "
                f"{missed}, I've put something below you can paste in \U0001F447")
    return (f"If you'd like to give your neighbours a heads-up about the {word} changes, I've put "
            f"them below, ready to paste into your street's group chat \U0001F447")


def xmas_post(db: Session, user: User, segment: str, today: date) -> str | None:
    """Their council's own holiday changes for their round, or None. Binjamin never sends a
    generic "check your council's website" message: no real dates, no post (and no prompt)."""
    when = "Christmas" if today <= XMAS_DAY else "the holidays"
    moves = xmas_moves(db, user) if segment == "street" else []
    council = user.property.council.name if user.property and user.property.council else ""
    if not (moves and council):
        return None
    lines = [f"\U0001F384 {council} bin days over {when}:"]
    lines += [f"\u2022 {a.strftime('%a %-d %b')} \u2192 {b.strftime('%a %-d %b')}" for a, b in moves]
    return "\n".join(lines)


def xmas_messages(db: Session, user: User, arm: str, segment: str, today: date) -> list[tuple[str, str]]:
    """(kind, text) to send after 'Nice one': prompt and post for the prompt arm, when there's a real
    post to share. The sign-off is in the 'Nice one' itself (done_text): it isn't worth a second buzz."""
    post = xmas_post(db, user, segment, today) if arm == "prompt" else None
    return [("xmas_share", xmas_prompt(segment, today)), ("xmas_share", post)] if post else []


def done_text(today: date) -> str:
    return f"Nice one \U0001F44D {xmas_signoff(today)}" if xmas_on(today) else "Nice one. I'll be in touch before the next one."


def _send_all(db: Session, phone: str, msgs: list[tuple[str, str]], asked: bool = False) -> list[str]:
    """Send each in turn, or none of them when together they're more than somebody gets in a week
    unasked (services/unasked.py). Returns the errors, if any. The Christmas list goes without a link card:
    it's the dates people pass on, not a picture of Binjamin (services/xmas_lists.py)."""
    import time as _time

    why = unasked.why_not(db, phone, msgs[0][0], len(msgs)) if msgs and not asked else None
    if why:
        log.info("not sent to …%s (%s): %s", phone[-4:], msgs[0][0], why)
        return [f"Not sent: {why}"]
    errors = []
    for kind, text in msgs:
        if get_provider().name == "meta":
            _time.sleep(0.7)  # keep them in order
        row = send_message(db, phone, text, kind=kind, asked=asked,
                           **({"preview": False} if kind == "xmas_list" else {}))
        if row.error:
            errors.append(row.error)
    return errors


def in_xmas_test(user: User, today: date) -> bool:
    """Whoever joined before the street lists began, until the test ends. Everybody since is asked to share
    once, the ordinary way (share_after_done), and never gets this as well."""
    from app.services import xmas_lists

    joined = user.created_at if user.created_at.tzinfo else user.created_at.replace(tzinfo=ZoneInfo("UTC"))
    return xmas_on(today) and joined.astimezone(ZoneInfo("Europe/London")).date() < xmas_lists.FROM


def xmas_after_done(db: Session, user: User, phone: str, today: date) -> None:
    """After the 'Nice one' reply: prompt and post (prompt arm, once)."""
    row = _xmas_arm(db, user)
    d = dict(row.diff or {})
    arm = d.get("arm", "control")
    if arm == "prompt" and d.get("sent"):
        return  # the prompt goes once
    segment = d.get("segment", "street")
    msgs = xmas_messages(db, user, arm, segment, today)
    if msgs and not _send_all(db, phone, msgs):  # only counts once something was shared
        row.diff = {**d, "sent": datetime.now(ZoneInfo("UTC")).isoformat()}
        analytics.track(user, "xmas_share_sent", segment=segment)


def xmas_preview(user: User, rest: str) -> "Reply | None":
    """XMAS PREVIEW [STREET|FAMILY|CONTROL|LIST] [AFTER], team numbers only: the same messages, now,
    without touching the test (no ChangeLog row, nothing counted)."""
    allowed = {p.strip() for p in get_settings().xmas_preview_phones.split(",") if p.strip()}
    if not user.phone_e164 or user.phone_e164 not in allowed:
        return None
    words = rest.split()
    if "LIST" in words:  # what someone signing up over Christmas gets, for this home
        return Reply("New sign-ups get this at the end of the welcome:", xmas_preview=("list", "", None))
    arm = "control" if "CONTROL" in words else "prompt"
    segment = "family" if "FAMILY" in words else "street"
    day = date(2026, 12, 28) if "AFTER" in words else date(2026, 12, 20)
    return Reply(done_text(day), xmas_preview=(arm, segment, day))


def _today_london() -> date:
    return datetime.now(ZoneInfo("Europe/London")).date()


SHARE_INTRO = ("Help your community and become a certified Binfluencer. Copy & Paste my next "
               "message to your street's group chat or a friend.")


def share_text(user: User) -> str:
    """The share nudge as one text (the template's fallback body)."""
    return f"If you want to share {get_settings().brand_name} with neighbours or friends, send them this link: {share_link(user)}"


# The Sunday message goes to people who haven't tapped Done, so it waits until Binjamin has been reminding
# them for at least a week. A Done says the reminder worked: they're asked there and then (Adnan, 26 Dec 2026).
SHARE_AFTER = timedelta(days=7)


def _reminded_for_a_week(db: Session, user: User, now_utc: datetime) -> bool:
    first = db.scalar(select(func.min(Reminder.sent_at)).where(
        Reminder.user_id == user.id, Reminder.sent_at.is_not(None),
        Reminder.status.in_([ReminderStatus.sent, ReminderStatus.done, ReminderStatus.snoozed])))
    if first is None:
        return False
    if first.tzinfo is None:
        first = first.replace(tzinfo=ZoneInfo("UTC"))
    return first <= now_utc - SHARE_AFTER


# Whoever joined from 22 December and had their street's list was asked before they'd had a reminder. They're
# asked once more from this day, after a Done, once they've had a week of reminders (Adnan, 26 Dec 2026).
ASK_AGAIN_FROM = datetime(2027, 1, 1, tzinfo=ZoneInfo("UTC"))


def _asked_only_by_a_list(db: Session, user: User, now_utc: datetime) -> bool:
    """Their list was their only ask, and it's time for the other one. Sending that moves share_nudged_at
    past ASK_AGAIN_FROM, so it goes once."""
    from app.services import xmas_lists

    at = user.share_nudged_at
    if now_utc < ASK_AGAIN_FROM or at is None or (at if at.tzinfo else at.replace(tzinfo=ZoneInfo("UTC"))) >= ASK_AGAIN_FROM:
        return False
    got = xmas_lists.row_for(db, user)
    return (user.status == UserStatus.active and bool(user.phone_e164) and got is not None
            and (got.diff or {}).get("list") == "sent" and not _sent_share(db, user)
            and _reminded_for_a_week(db, user, now_utc))


def _sent_share(db: Session, user: User) -> bool:
    return db.scalar(select(Outbox.id).where(Outbox.to_phone == user.phone_e164, Outbox.kind == "share",
                                             Outbox.error.is_(None)).limit(1)) is not None


def _wants_share(db: Session, user: User) -> bool:
    """One nudge per person, and none for somebody who has asked for the message to forward themselves.
    Whoever had a street's Christmas list is asked later (_asked_only_by_a_list). It's about Binjamin itself, so it goes
    whatever they said about other Alfred services at sign-up (marketing_consent_at covers those offers,
    not this)."""
    return (user.status == UserStatus.active and user.share_nudged_at is None and bool(user.phone_e164)
            and not _sent_share(db, user))


def share_after_done(db: Session, user: User, phone: str, now_utc: datetime | None = None) -> bool:
    """They just tapped Done on a reminder, their first or a later one: the product worked, and the
    chat window is open, so the nudge goes now as free text (no template, no charge)."""
    from app.services import inbox

    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    if not _wants_share(db, user) and not _asked_only_by_a_list(db, user, now_utc):
        return False
    if inbox.talking(db, user, now_utc) or unasked.why_not(db, phone, "share", 2, now_utc):
        return False  # they're waiting for us, or it's too much this week: another Done will come
    send_share(db, phone, user, kind="share")
    user.share_nudged_at = now_utc
    return True


def send_share(db: Session, phone: str, user: User, kind: str, intro: str = SHARE_INTRO) -> None:
    """The intro, then the message to forward as its own bubble."""
    import time

    send_message(db, phone, intro, kind=kind)
    if get_provider().name == "meta":
        time.sleep(0.7)  # keep them in order
    send_message(db, phone, share_message(user), kind=kind)
    analytics.track(user, "share_message_sent", trigger=kind)


def share_nudges(db: Session, now_utc: datetime | None = None) -> int:
    """Sunday 7:30pm: the share nudge for everyone whose first reminded collection has been and
    gone and who hasn't had it yet (didn't tap Done), so it lands the first Sunday evening after
    Binjamin has done its job, when people are messaging and thinking about the week ahead. Goes as the
    META_SHARE_TEMPLATE template; without one (Meta still reviewing it) nobody is sent anything
    and they stay in the queue. Returns how many were sent."""
    from app.services import inbox

    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    s = get_settings()
    if not s.sunday_share:
        return 0
    can_template = uses_template(s.meta_share_template)
    if not can_template and hasattr(get_provider(), "send_template"):
        return 0  # real WhatsApp but no approved template: free text wouldn't arrive
    today = now_utc.astimezone(ZoneInfo(s.timezone)).date()
    reminded = (select(Reminder.user_id)
                .where(Reminder.status.in_([ReminderStatus.sent, ReminderStatus.done,
                                            ReminderStatus.snoozed]),
                       Reminder.collection_date < today))
    users = [u for u in db.scalars(select(User).where(User.id.in_(reminded)))
             if _wants_share(db, u) and _reminded_for_a_week(db, u, now_utc) and not inbox.talking(db, u, now_utc)]
    # Readable copy of the bin_share_sunday template (docs/whatsapp-templates.md, section 4)
    jobs = [(u.phone_e164, [s.brand_name, share_link(u)],
             f"Hope {s.brand_name} made bin day a bit easier this week \U0001F3A9 Know a neighbour "
             f"who always forgets theirs? Pop this link in your street's group chat or send it to "
             f"a friend: {share_link(u)} \U0001F517") for u in users]
    rows = send_template_batch(db, s.meta_share_template, jobs, kind="share")
    sent = 0
    for u, row in zip(users, rows):
        if not row.error:
            u.share_nudged_at = now_utc
            sent += 1
    db.commit()
    return sent


# ---- website sign-ups that never sent their hi -------------------------------------------------

SIGNUP_NUDGE_MINUTES = 12
SIGNUP_NUDGE_TEXT = ("Your bin reminders are nearly ready. Tap Start reminders to switch them on, "
                     "or ignore this if it wasn't you.")


def signup_nudges(db: Session, now_utc: datetime | None = None) -> int:
    """Every few minutes: anyone who reached the last step SIGNUP_NUDGE_MINUTES ago, typed a
    number and ticked the terms, but whose message never came, gets one nudge with a Start
    reminders button (META_SIGNUP_NUDGE_TEMPLATE). Tapping it is their hi. Without an approved
    template nothing is sent: free text to a number that hasn't messaged us wouldn't arrive."""
    now_utc = now_utc or datetime.now(ZoneInfo("UTC"))
    s = get_settings()
    can_template = uses_template(s.meta_signup_nudge_template)
    if not can_template and hasattr(get_provider(), "send_template"):
        return 0
    due = now_utc - timedelta(minutes=SIGNUP_NUDGE_MINUTES)
    stale = now_utc - timedelta(hours=24)  # a day later it's no longer a nudge
    users = db.scalars(select(User).where(
        User.status == UserStatus.pending, User.phone_e164.is_not(None),
        User.consent_at.is_not(None), User.signup_nudged_at.is_(None),
        User.hi_prompted_at.is_not(None), User.hi_prompted_at <= due,
        User.hi_prompted_at >= stale)).all()
    users = [u for u in users if u.bin_settings and u.wa_step is None]
    jobs = [(u.phone_e164, [], SIGNUP_NUDGE_TEXT) for u in users]
    rows = send_template_batch(db, s.meta_signup_nudge_template, jobs, kind="signup_nudge",
                               buttons=[START_PAYLOAD])
    for u in users:
        u.signup_nudged_at = now_utc  # once, whether or not it got through
        analytics.track(u, "signup_nudge_sent")
    db.commit()
    return sum(1 for r in rows if not r.error)


UNRECOGNISED_KEEP_DAYS = 90


def purge_unrecognised(db: Session, now_utc: datetime | None = None) -> int:
    """Delete messages the bot couldn't understand once they're UNRECOGNISED_KEEP_DAYS old
    (they're residents' own words, so we don't keep them longer than we need)."""
    cutoff = (now_utc or datetime.now(ZoneInfo("UTC"))) - timedelta(days=UNRECOGNISED_KEEP_DAYS)
    old = db.scalars(select(ChangeLog).where(ChangeLog.kind == "unrecognised",
                                             ChangeLog.detected_at < cutoff)).all()
    for row in old:
        db.delete(row)
    db.commit()
    return len(old)


def welcome_parts(db: Session, user: User, seen_days: bool = False) -> list[str]:
    """The welcome, sent the moment reminders go on as separate short messages: we found their
    home and got the calendar from their council (the reassurance), the first collection and
    when they'll hear from us, and (welcome_share) a nudge to share it with neighbours. The
    only playful messages: reminders themselves stay plain. Opens the 24-hour window too.
    seen_days: they joined in this chat and said yes to their bins a moment ago, so the first is left out."""
    first = db.scalar(select(Reminder).where(Reminder.user_id == user.id)
                      .order_by(Reminder.send_at))
    clock = _clock(user.reminder_time)
    # "night_before" is the evening before, at any time the resident picks (4pm is an option).
    # Bot messages say "the evening before", never "the day before" or "the night before". (The
    # share message, which is marketing copy, says "the night before": share_message.)
    when = ("the evening before" if user.reminder_mode == ReminderMode.night_before
            else "on the morning")
    brand = get_settings().brand_name
    home, council = home_line(user), council_name(user)
    hello = f"{brand} here! Found you at {home}. Lovely spot." if home else f"{brand} here!"
    if user.property is not None and not user.bin_settings:
        # We couldn't get them at sign-up, whoever's fault it was: they left their number for us to fetch the
        # days later (signup.chase_calendars sends calendar_ready_text when they arrive).
        from app.services.own_days import can_wait

        who = council or "your council"
        if not can_wait(user.property.council):
            return [hello, f"I can't look up bin days at {who}. Tell me them here and I'll start "
                           "straight away. It takes a few taps."]
        return [hello, f"I couldn't get your bin days from {who} just now. I'll keep trying. Once I have them, you'll hear from me the evening before each collection."
                       "\n\nKnow them already? Tell me and I'll start straight away."]
    if user.bin_settings and all(b.bin_type_id is None for b in user.bin_settings):
        # Nobody at the council told us these (Buckinghamshire, 23 Dec 2026: thanked for a chat with
        # the council about a bin somebody had typed in themselves)
        hello += ("\n\nI've got your bin days from somebody else on your postcode." if user.lookup_source == "neighbours"
                  else f"\n\nI've got your bin days from {council}'s map." if user.lookup_source == "map" and council
                  else f"\n\n{council} gave me your street's bin days earlier, so I've used those." if user.lookup_source == "saved" and council
                  else "\n\nI've saved the bin days you gave me.")
    elif council:
        hello += (f"\n\nI've had a word with my friends at {council} and got your bin rounds "
                  f"all worked out.")
    parts = [] if seen_days else [hello]
    if first:
        names = [bin_tag(b) for b in first.bins]
        bins = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
        parts.append(f"Next up: {bins} on {first.collection_date.strftime('%a %-d %b')}. "
                     f"I'll give you a nudge at {clock} {when}.")
    else:
        parts.append(f"I'll give you a nudge at {clock} {when} each collection.")
    if re.sub(r"\D", "", get_settings().meta_display_number):
        parts.append(SAVE_ME)
    nudge = welcome_share(user)
    if nudge:
        parts.append(nudge)
    return [p[:4096] for p in parts]  # WhatsApp's text limit; each is far shorter in practice


def calendar_ready_text(db: Session, user: User) -> str:
    """Sent once, when a waiting resident's council finally answers (signup.chase_calendars)."""
    first = db.scalar(select(Reminder).where(Reminder.user_id == user.id,
                                             Reminder.status == ReminderStatus.scheduled)
                      .order_by(Reminder.send_at))
    council = council_name(user) or "your council"
    text = f"Got them! {council} answered and your bin days are in."
    if first:
        names = [bin_tag(b) for b in first.bins]
        bins = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
        text += (f" Next up: {bins} on {first.collection_date.strftime('%a %-d %b')}. I'll give "
                 f"you a nudge at {_clock(user.reminder_time)} the evening before.")
    return text[:4096]


def home_line(user: User) -> str:
    """Their home as people say it: '12 Church Street, Malmesbury' (number and street, then the
    place), from the address search. The place is the one they'd say they live in: a post town can be miles
    away (Petts Wood's is Orpington). Empty if we don't have an address."""
    prop = user.property
    if prop is None or not prop.address_line:
        return ""
    pc = (prop.postcode or "").replace(" ", "").upper()
    parts = [p.strip() for p in prop.address_line.split(",") if p.strip()
             and p.replace(" ", "").upper() != pc]
    if not parts:
        return ""
    # "46, SILVERDALE ROAD, ..." -> "46 Silverdale Road"; "FLAT 2, 10 ELM ROAD" stays as written
    merged = []
    for part in parts:  # a bare house number joins the street after it
        if merged and re.fullmatch(r"\d+[A-Za-z]?", merged[-1].split(", ")[-1]) and not re.match(r"\d", part):
            merged[-1] = f"{merged[-1]} {part}"
        else:
            merged.append(part)
    parts = merged
    if len(parts) > 2 and re.match(r"(flat|apartment|unit|maisonette)\b", parts[0], re.I):
        parts = [f"{parts[0]}, {parts[1]}"] + parts[2:]  # "Flat 2, 10 High Street"
    street, town = parts[0], prop.locality or (parts[-1] if len(parts) > 1 else "")
    fix = lambda t: re.sub(r"\b[A-Z][A-Z']+\b", lambda m: m.group(0).capitalize(), t)  # SHOUTY -> Shouty
    if town.lower() == street.lower():
        town = ""
    return ", ".join(x for x in (fix(street), _place_name(fix(town))) if x)


_SMALL = re.compile(r"(?<=[ -])(On|Upon|In|Le|The|Of|Under|By|Sub|Super|Next|Cum|Juxta|With|And|En|Y)(?=[ -])")


def _place_name(name: str) -> str:
    """'Stow On The Wold' -> 'Stow on the Wold'."""
    return re.sub(r"\bD'([a-z])", lambda m: f"D'{m.group(1).upper()}",
                  _SMALL.sub(lambda m: m.group(0).lower(), name))


def council_name(user: User) -> str:
    """'Wiltshire Council', 'Hammersmith and Fulham Council'. Names that already say council
    (or city) stay as they are."""
    c = user.property.council if user.property else None
    if c is None or not c.name:
        return ""
    return c.name if re.search(r"\b(council|corporation)\b", c.name, re.I) else f"{c.name} Council"


def display_number() -> str:
    """The business number written for people: +44 7849 468697."""
    d = re.sub(r"\D", "", get_settings().meta_display_number)
    return f"+{d[:2]} {d[2:6]} {d[6:]}" if d.startswith("44") and len(d) == 12 else f"+{d}"


def invite_text(code: str) -> str:
    """What a personal WhatsApp invite pre-fills: the reference lets Binjamin credit whoever
    shared it when their friend finishes signing up (wa_signup.REF_RE reads it)."""
    return f"Hey {get_settings().brand_name} \U0001F44B (invited by a neighbour, ref {code})"


def invite_wa_link(code: str) -> str:
    """wa.me link with invite_text() ready to send (only old invites still use it)."""
    digits = re.sub(r"\D", "", get_settings().meta_display_number)
    return f"https://wa.me/{digits}?text={quote(invite_text(code))}"


def _already_invited(user: User, code: str) -> str:
    """Reply when someone already signed up sends an invite message (an old /w/ link)."""
    return ("You're already signed up, so no need for an invite \U0001F44D To share me with friends "
            f"and neighbours, send them your link: {share_link(user)}")




def local_number() -> str:
    """The business number as people write it in the UK: 07849 468697."""
    d = re.sub(r"\D", "", get_settings().meta_display_number)
    return f"0{d[2:6]} {d[6:]}" if d.startswith("44") and len(d) == 12 else display_number()


def welcome_share(user: User) -> str | None:
    """The fourth welcome message: asks them to forward the next one (share_message, with their
    tracked link) to neighbours or the street group. Only once there's a business number. It counts as their one share
    nudge (share_nudges). Off unless SHARE_IN_WELCOME: asking before Binjamin has reminded them
    of anything was too soon (they share after their first Done, or on Sunday evening)."""
    s = get_settings()
    if not s.share_in_welcome or not re.sub(r"\D", "", s.meta_display_number):
        return None
    return SHARE_INTRO


def binjamin_card() -> dict:
    """Binjamin's contact card, for people to forward. With wa_id set,
    WhatsApp shows it as the business account, with a Message button."""
    s = get_settings()
    d = re.sub(r"\D", "", s.meta_display_number)
    return {"name": {"formatted_name": s.brand_name, "first_name": s.brand_name},
            "org": {"company": f"{s.brand_name} by {s.parent_name}"},
            "phones": [{"phone": display_number(), "type": "WORK", "wa_id": d}],
            "urls": [{"url": s.public_base_url.rstrip("/"), "type": "WORK"}]}


# Until Meta approves the name he shows up as a bare number, which nobody finds again. Its own
# message, without the contact card that used to follow it.
SAVE_ME = "Save my number as a contact so you don't lose me."


def tomorrow_note(db: Session, user: User, now: datetime | None = None) -> str | None:
    """Signing up after a reminder's time: that reminder won't come, so the welcome ends with it
    instead ("And don't forget your … tomorrow!", or "… today, out by 7am!" before 7am on a
    collection day)."""
    from app.services.signup import SAME_DAY_CUTOFF

    tz = ZoneInfo(user.timezone or "Europe/London")
    now = (now or datetime.now(tz)).astimezone(tz)
    cal = effective_collections(db, user)
    # Signing up in the small hours of a collection day: its reminder went last evening, and
    # the bins still need to go out this morning.
    today = cal.get(now.date()) if now.time() < SAME_DAY_CUTOFF else None
    if today:
        return f"And don't forget your {_join([bin_tag(b) for b in today])} today, out by 7am!"
    tomorrow = now.date() + timedelta(days=1)
    bins = cal.get(tomorrow)
    if not bins or send_at_for(user, tomorrow) > now:
        return None
    return f"And don't forget your {_join([bin_tag(b) for b in bins])} tomorrow!"


def welcome_message(db: Session, user: User, seen_days: bool = False) -> str:
    """The whole welcome as one text (what the API and tests return)."""
    note = tomorrow_note(db, user)
    share = [share_message(user)] if welcome_share(user) else []
    return "\n\n".join(welcome_parts(db, user, seen_days) + share + ([note] if note else []))


def send_welcome(db: Session, phone: str, user: User, via: str = "website",
                 seen_days: bool = False) -> str:
    """Send the welcome as its separate messages. The first is recorded as kind "welcome" (one
    per sign-up), the rest as "welcome_more". Returns the whole text."""
    import time

    real = get_provider().name == "meta"
    if welcome_share(user):  # the share nudge rides on the welcome: no second one later
        user.share_nudged_at = datetime.now(ZoneInfo("UTC"))
    parts = welcome_parts(db, user, seen_days)
    share = welcome_share(user)
    for i, part in enumerate(parts):
        if i and real:
            time.sleep(0.7)  # WhatsApp doesn't promise order: a beat apart keeps them in sequence
        if i and part is parts[-1] and user.property is not None and not user.bin_settings:
            send_reply(db, phone, part, kind="welcome_more", buttons=[("give:start", "Tell you my days")])
        else:
            send_message(db, phone, part, kind="welcome" if i == 0 else "welcome_more")
        if share and part == share:  # then the message to forward, with their tracked link
            if real:
                time.sleep(0.7)
            send_message(db, phone, share_message(user), kind="welcome_share")
    note = tomorrow_note(db, user)
    if note:  # tomorrow's reminder time has already gone: say it now, last
        if real:
            time.sleep(0.7)
        send_message(db, phone, note, kind="welcome_more")
    from app.services import inbox as _inbox, xmas_lists

    xmas_lists.end_welcome(db, user, phone)  # over Christmas: their road's bin days to pass on
    db.flush()

    _inbox.announce_signup(db, user, via)  # every sign-up gets one welcome: the Slack tracker
    analytics.track(user, "reminders_switched_on", via=via, mode=user.reminder_mode.value,
                    time=user.reminder_time, offers_ok=user.marketing_consent_at is not None,
                    bins=sum(1 for b in user.bin_settings if b.enabled))
    return welcome_message(db, user, seen_days)


def hi_text() -> str:
    """The message the website's last step puts in their WhatsApp, ready to send: plain words
    saying what it does, no code to puzzle over. We know who they are from the number they
    message from (the one they typed on the site)."""
    return f"Hi {get_settings().brand_name}, please start my bin reminders"


def start_link(code: str | None = None) -> str:
    """wa.me link that opens WhatsApp with hi_text() ready to send. (`code` is ignored: links from
    before the change carried one, and those messages still work.)"""
    digits = re.sub(r"\D", "", get_settings().meta_display_number)
    return f"https://wa.me/{digits}?text={quote(hi_text())}"


# Their sign-up message: today's "please start my bin reminders", or "I'M BIN" from links and QR
# codes made before (still out there in old tabs and screenshots).
HI_RE = re.compile(r"\bstart\s+my\s+bin\s+reminders\b|\bI\s*['’]?\s*M\s+BIN\b", re.IGNORECASE)
START_PAYLOAD = "START_REMINDERS"  # the Start reminders button on the sign-up nudge template


def is_hi(text: str) -> bool:
    return bool(HI_RE.search(text or "")) or (text or "").strip() == START_PAYLOAD


_START_RE = re.compile(r"\bstart my reminders\s+([A-Za-z0-9]{6})\b", re.IGNORECASE)


def _handle_hi(db: Session, phone: str, text: str) -> tuple[str, str] | None:
    """'Hi <brand>, start my reminders <code>': the resident proving the number is theirs.
    Turns their reminders on and sends the welcome (free text: they've just messaged us).
    If they wrote from a different number than they typed, the one they wrote from wins."""
    m = _START_RE.search(text)
    if not m:
        return None
    user = db.scalar(select(User).where(User.start_code == m.group(1).upper()))
    if not user:
        sender = db.scalar(select(User).where(User.phone_e164 == phone))
        if sender and sender.status == UserStatus.active:
            return 'Your reminders are already on. Message "settings" to change them.', "reply"
        return None
    from app.services import kept_invites

    holder = db.scalar(select(User).where(User.phone_e164 == phone, User.id != user.id))
    if holder:  # an older sign-up on this number: the person holding the phone moves over
        kept_invites.put_by(db, holder)
        holder.phone_e164 = None
        holder.status = UserStatus.stopped
        rebuild_reminders(db, holder)
        db.flush()
    user.phone_e164 = phone
    user.start_code = None
    user.status = UserStatus.active
    rebuild_reminders(db, user)
    kept_invites.give_back(db, user)
    credit_referral(db, user)
    return send_welcome(db, phone, user), "welcome"


# ---- WhatsApp commands: change reminder time and bins -------------------------------------------

_TIME_RE = re.compile(r"^(\d{1,2})(?:[:.](\d{2}))?\s*(AM|PM)?$")
_CATEGORY_ORDER = list(_CATEGORY_NAMES)
_DEFAULT_TIME = {ReminderMode.night_before: "19:00", ReminderMode.morning_of: "06:30"}


def _clock(hhmm: str) -> str:
    """'19:00' -> '7pm', '06:30' -> '6:30am'."""
    hh, mm = (int(x) for x in hhmm.split(":"))
    return f"{hh % 12 or 12}{f':{mm:02d}' if mm else ''}{'pm' if hh >= 12 else 'am'}"


def parse_time(raw: str, mode: ReminderMode) -> str | None:
    """'4pm', '16:00', '6.30am', '7' -> 'HH:MM', or None if it isn't a time.
    A bare hour follows the reminder mode: 7 is 7pm the evening before, 7am on the morning.
    A zero-padded or 24-hour time (07:00, 16:00) is taken as written."""
    m = _TIME_RE.match(raw.strip().upper().replace(" ", ""))
    if not m:
        return None
    hh, mm, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if mm > 59:
        return None
    if ampm:
        if not 1 <= hh <= 12:
            return None
        hh = hh % 12 + (12 if ampm == "PM" else 0)
    elif hh > 23:
        return None
    elif 1 <= hh <= 11 and not raw.strip().startswith("0"):
        if mode == ReminderMode.night_before:
            hh += 12
    return f"{hh:02d}:{mm:02d}"


def _when(user: User) -> str:
    return ("the evening before" if user.reminder_mode == ReminderMode.night_before
            else "on the morning of collection")


@dataclass
class Reply:
    """A reply to the resident: text, optionally with reply buttons (id, title) or a list menu
    (button label + sections of (id, title, description) rows)."""
    text: str
    buttons: list = field(default_factory=list)
    list_button: str = ""
    sections: list = field(default_factory=list)
    share: bool = False  # follow it with the message to forward (share_message), then the card
    xmas_preview: tuple | None = None  # (arm, segment, day): XMAS PREVIEW for team numbers
    team: str = ""  # answered, and the team should see it too (inbox.post's reason)


SETTINGS_BUTTON = ("menu:settings", "Settings")
# The times offered in the menu: (id, title). Typed TIME 5:45pm still works for anything else.
DAY_BEFORE_TIMES = [("16:00", "4pm"), ("17:00", "5pm"), ("18:00", "6pm"), ("19:00", "7pm"), ("20:00", "8pm"), ("21:00", "9pm")]


def _evening_ok(hhmm: str) -> bool:
    """Reminders go the evening before: any time from noon to 11pm the day before."""
    return "12:00" <= hhmm <= "23:00"


def _evening_only(user: User) -> Reply:
    return Reply("I only send reminders the evening before, so there's time to put your bins out. "
                 "Pick a time:", list_button="Pick a time", sections=time_menu(user).sections)


def _user_bins(db: Session, user: User) -> list[UserBinSetting]:
    """The resident's bins in a fixed order."""
    rows = db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id)).all()
    rank = {c: i for i, c in enumerate(_CATEGORY_ORDER)}
    return sorted(rows, key=lambda s: (rank.get(s.category.value, 99), s.label.lower(), s.id))


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _next_reminder(db: Session, user: User, label: str | None = None) -> str:
    """' Next: Recycling on Wed 4 Nov.' from the rebuilt schedule ('' if nothing is due)."""
    for r in db.scalars(select(Reminder).where(Reminder.user_id == user.id,
                                               Reminder.status == ReminderStatus.scheduled)
                        .order_by(Reminder.send_at)):
        names = [bin_tag(b) for b in r.bins]
        if label is None or label in [b["label"] for b in r.bins]:
            return f" Next: {_join(names)} on {r.collection_date.strftime('%a %-d %b')}."
    return ""


_OFF_NOTE = " Reminders are paused at the moment. Reply START to turn them back on."


# ---- menus -------------------------------------------------------------------------------------

def share_reply() -> Reply:
    """Settings → Share Binjamin (or typed "share"): the message to forward follows, with their
    tracked link, then Binjamin's card for anyone who'd rather forward that."""
    return Reply("Forward my next message to your street's group chat or a friend \U0001F447", share=True)


def settings_menu(db: Session, user: User) -> Reply:
    on = [b.label for b in _user_bins(db, user) if b.enabled]
    paused = user.status != UserStatus.active
    text = (f"Your reminders: {_when(user)} at {_clock(user.reminder_time)}"
            + (" (paused)" if paused else "") + ".\n"
            + f"Bins on: {', '.join(on) if on else 'none'}.\n"
            + "What would you like to change?")
    last = ("menu:resume", "Turn reminders on", "") if paused else ("menu:pause", "Pause reminders", "")
    rows = [("menu:time", "Reminder time", "When I message you the evening before"),
            ("menu:bins", "My bins", "Turn bins on or off"),
            ("give:kinds", "Add a bin", "One I don't remind you about yet"),
            ("menu:wrong", "Wrong collection day", "Tell us your days don't match"),
            ("menu:share", f"Share {get_settings().brand_name}"[:24], "Send me to your neighbours"),
            last,
            ("menu:delete", "Delete my data", "Remove your account for good")]
    return Reply(text, list_button="Settings", sections=[("Settings", rows)])


def time_menu(user: User) -> Reply:
    def rows(times, prefix, mode):
        return [(f"{prefix}:{hhmm}", title,
                 "Current" if user.reminder_mode == mode and user.reminder_time == hhmm else "")
                for hhmm, title in times]
    # Evening before only: a morning-of reminder lands after many councils' 6-7am pickups. Morning
    # times still work if typed (MORNING 6:30am) or tapped from an old menu.
    return Reply("Pick a time for your reminders.", list_button="Pick a time", sections=[
        ("Evening before", rows(DAY_BEFORE_TIMES, "time", ReminderMode.night_before))])


def _daily_bins(db: Session, user: User) -> list:
    from app.services.signup import bins_out

    return [b for b in bins_out(db, user) if b.daily]


_DAY_NAMES = {"MON": "Monday", "TUE": "Tuesday", "WED": "Wednesday", "THU": "Thursday",
              "FRI": "Friday", "SAT": "Saturday", "SUN": "Sunday"}


def wrong_day_menu(db: Session, user: User, reminder: Reminder | None) -> Reply:
    """'Wrong collection day': let them put it right here in the chat. A Glasgow resident tapped
    Wrong, typed "Sunday" and got nowhere (Dec 2026): the old reply pointed at a button that
    only exists on the website. One bin on the reminder: straight to the days. Several: which."""
    bins = [b for b in _user_bins(db, user) if b.enabled]
    if reminder is not None:
        on = {b.get("label") for b in reminder.bins}
        bins = [b for b in bins if b.label in on] or bins
    if not bins:
        return Reply("Thanks, noted.", buttons=[SETTINGS_BUTTON])
    if len(bins) == 1:
        return _day_menu(bins[0])
    rows = [(f"wbin:{b.id}", b.label[:24], "") for b in bins[:10]]
    return Reply("Thanks for telling me. Which bin is on the wrong day?",
                 list_button="Pick a bin", sections=[("Your bins", rows)])


def _day_menu(b: UserBinSetting) -> Reply:
    rows = [(f"wday:{b.id}:{k}", v, "") for k, v in _DAY_NAMES.items()]
    return Reply(f"Which day does your {b.label} actually go out?", list_button="Pick a day",
                 sections=[("Collection day", rows)])


def _set_own_day(db: Session, user: User, b: UserBinSetting, day: str) -> Reply:
    """Move this bin to the day they saw the lorry, keeping how often it goes (from the council's
    pattern, weekly if we can't tell). Council holiday changes still apply."""
    from app.services import holidays
    from app.services.schedule import schedule_for

    today = datetime.now(ZoneInfo(get_settings().timezone)).date()
    council = {c["bin_type_id"]: c for c in schedule_for(db, user.property)} if user.property else {}
    cb = council.get(b.bin_type_id) or {}
    freq = cb.get("frequency") if cb.get("frequency") in ("weekly", "fortnightly", "three_weekly", "four_weekly") \
        else (b.override_rule or {}).get("frequency", "weekly")
    upcoming = sorted(d for d in (cb.get("dates") or []) if d >= today.isoformat())
    base = date.fromisoformat(upcoming[0]) if upcoming else today
    shift = (list(_DAY_NAMES).index(day) - base.weekday()) % 7
    if shift > 3:
        shift -= 7  # the nearest such day, so a fortnightly bin keeps its week
    anchor = base + timedelta(days=shift)
    period = {"weekly": 7, "fortnightly": 14, "three_weekly": 21, "four_weekly": 28}.get(freq, 7)
    while anchor < today:
        anchor += timedelta(days=period)
    gss = user.property.council.gss_code if user.property and user.property.council else None
    b.override_rule = {"days": [day], "frequency": freq, "anchor": anchor.isoformat(),
                       "moves": holidays.council_moves(gss, b.category.value)}
    db.flush()
    rebuild_reminders(db, user)
    analytics.track(user, "own_day_set", category=b.category.value, day=day)
    every = {"weekly": "every", "fortnightly": "every other", "three_weekly": "every third",
             "four_weekly": "every fourth"}.get(freq, "every")
    return Reply(f"Thanks, fixed. Your {b.label} now goes out {every} {_DAY_NAMES[day]}."
                 f"{_next_reminder(db, user, b.label)}",
                 buttons=[("menu:bins", "My bins"), ("menu:done", "Done")])


def bins_menu(db: Session, user: User) -> Reply:
    bins = _user_bins(db, user)
    if not bins:
        return Reply("You don't have any bins set up yet.",
                     buttons=[("give:start", "Tell you my days"), SETTINGS_BUTTON])
    daily = {b.label for b in _daily_bins(db, user)}
    rows = [(f"bin:{b.id}", b.label[:24],
             "Collected daily, no reminders" if b.label in daily and b.enabled
             else "On, tap to turn off" if b.enabled else "Off, tap to turn on")
            for b in bins[:10]]
    if len(rows) < 10:  # as many as WhatsApp shows; Settings has it too
        rows.append(("give:kinds", "Add a bin", "One that isn't here"))
    return Reply("Tap a bin to turn its reminders on or off.", list_button="Your bins",
                 sections=[("Your bins", rows)])


def _set_time(db: Session, user: User, mode: ReminderMode, hhmm: str) -> Reply:
    user.reminder_mode, user.reminder_time = mode, hhmm
    rebuild_reminders(db, user)
    analytics.track(user, "reminder_time_changed", mode=mode.value, time=hhmm)
    tail = _next_reminder(db, user) if user.status == UserStatus.active else _OFF_NOTE
    return Reply(f"Done. I'll remind you {_when(user)} at {_clock(hhmm)}.{tail}")


def _set_bin(db: Session, user: User, b: UserBinSetting, on: bool) -> Reply:
    after = [("menu:bins", "My bins"), ("menu:done", "Done")]
    if b.enabled == on:
        return Reply(f"{b.label} is already {'on' if on else 'off'}.", buttons=after)
    b.enabled = on
    db.flush()
    rebuild_reminders(db, user)
    analytics.track(user, "bin_switched_on" if on else "bin_switched_off",
                    category=b.category.value)
    if on:
        tail = _next_reminder(db, user, b.label) if user.status == UserStatus.active else _OFF_NOTE
        return Reply(f"{b.label} is back on.{tail}", buttons=after)
    if not any(x.enabled for x in _user_bins(db, user)):
        return Reply(f"{b.label} is off. That was your last bin, so you'll get no reminders until "
                     "you turn one back on.", buttons=after)
    return Reply(f"{b.label} is off. I won't remind you about it.", buttons=after)


def _pause(db: Session, user: User) -> Reply:
    user.status = UserStatus.stopped
    rebuild_reminders(db, user)
    analytics.track(user, "reminders_paused")
    return Reply("Reminders are off. Reply START or tap Turn reminders on when you want them back.",
                 buttons=[("menu:resume", "Turn reminders on")])


def _resume(db: Session, user: User) -> Reply:
    user.status = UserStatus.active
    rebuild_reminders(db, user)
    analytics.track(user, "reminders_resumed")
    return Reply(f"Reminders are back on.{_next_reminder(db, user)}")


def _find_bin(bins: list[UserBinSetting], ref: str) -> list[UserBinSetting]:
    ref = ref.strip().lower()
    if ref.isdigit():
        n = int(ref)
        return [bins[n - 1]] if 1 <= n <= len(bins) else []
    for test in (lambda b: b.label.lower() == ref,
                 lambda b: ref in b.label.lower(),
                 lambda b: ref in b.category.value or ref in _CATEGORY_NAMES[b.category.value].lower()):
        hits = [b for b in bins if test(b)]
        if hits:
            return hits
    return []


def _tap(db: Session, user: User, tap: str) -> Reply | None:
    """A tapped button or list row: stable ids, never trusted blindly (bins must be the sender's)."""
    kind, _, arg = tap.partition(":")
    if kind == "give":  # their bin days, from them (services/own_days.py)
        from app.services import own_days

        return own_days.start(db, user) if arg == "start" and not user.bin_settings else own_days.tap(db, user, arg)
    if kind == "menu":
        analytics.track(user, "menu_tapped", item=arg)
        return {"settings": lambda: settings_menu(db, user), "time": lambda: time_menu(user),
                "bins": lambda: bins_menu(db, user), "pause": lambda: _pause(db, user),
                "resume": lambda: _resume(db, user),
                "share": lambda: share_reply(),
                "done": lambda: Reply("All set.")}.get(arg, lambda: settings_menu(db, user))()
    if kind == "time_m":  # a morning time tapped on an old menu: evening only now
        return _evening_only(user)
    if kind == "time":
        if arg not in dict(DAY_BEFORE_TIMES):
            return time_menu(user)
        return _set_time(db, user, ReminderMode.night_before, arg)
    if kind == "wbin":  # "Wrong collection day": which bin
        b = db.get(UserBinSetting, arg)
        if b is None or b.user_id != user.id:
            return bins_menu(db, user)
        return _day_menu(b)
    if kind == "wday":  # "Wrong collection day": the day it really goes out
        sid, _, day = arg.partition(":")
        b = db.get(UserBinSetting, sid)
        if b is None or b.user_id != user.id or day not in _DAY_NAMES:
            return bins_menu(db, user)
        return _set_own_day(db, user, b, day)
    if kind == "bin":
        b = db.get(UserBinSetting, arg)
        if b is None or b.user_id != user.id:
            return bins_menu(db, user)
        return _set_bin(db, user, b, not b.enabled)
    return None


_TAP_RE = re.compile(r"^(give|menu|time|time_m|bin|wbin|wday):[A-Za-z0-9:_]+$")
# "turn off garden", "switch the garden bin off", "no garden", "stop garden", "turn on garden"
_PHRASE_RES = [
    (re.compile(r"^(?:turn|switch)\s+(off|on)\s+(?:the\s+|my\s+)?(.+)$", re.IGNORECASE), None),
    (re.compile(r"^(?:turn|switch)\s+(?:the\s+|my\s+)?(.+?)\s+(off|on)$", re.IGNORECASE), "swap"),
    (re.compile(r"^(no|stop|off|on)\s+(?:the\s+|my\s+)?(.+)$", re.IGNORECASE), None),
]


# ---- questions about their collections: "when's my next collection?", "is it recycling this week?"

# A question about timing: when / next / which bin / tomorrow / this week (plus a bin word below).
# "Do you do bulky waste?" or "can you remind me about glass?" aren't: they go to the team.
_ASK_RE = re.compile(r"\b(when|whens|when's|what day|which day|what days|which days|next|"
                     r"which bins?|what bins?|tomorrow|today|tonight|this week|bin day|"
                     r"my dates|dates|schedule|calendar|upcoming|coming up)\b",
                     re.IGNORECASE)
# Asking for the list rather than just the next one
_LIST_RE = re.compile(r"\b(dates|schedule|calendar|upcoming|coming up|what days|which days|all)\b",
                      re.IGNORECASE)
_TOPIC_RE = re.compile(r"\b(collections?|collected|collecting|bins?|bin day|pick ?ups?|picked up|"
                       r"rubbish|recycling|waste|garbage|trash|refuse|garden|food|caddy|glass|"
                       r"bottles|paper|cardboard|landfill|general|going out|goes out|go out|put out|"
                       r"dates?|schedule|calendar|days|upcoming|coming up)\b",
                       re.IGNORECASE)
# Requests and complaints, not questions: settings changes, missed or wrong collections, and
# holiday questions we can't answer from the calendar alone (those go to the team inbox)
_NOT_A_QUESTION_RE = re.compile(r"\b(turn|switch|stop|pause|delete|change|remind me at|wrong|missed|"
                                r"didn'?t|wasn'?t|weren'?t|not been|never|forgot|complain\w*|"
                                r"christmas|xmas|easter|bank holidays?|new year|boxing day)\b",
                                re.IGNORECASE)
# The whole message is just a time: "What is tomorrow?", "whats on tonight", "tomorrow?",
# "anything this week?". Sent to a bin bot, that's a question about their bins.
_BARE_TIME_RE = re.compile(
    r"(?:(?:so |and |ok |hi |hey )?(?:what(?:'?s| is| are| about)?|whats|is (?:there|it) anything|anything|"
    r"which ones?|which)\s+)?(?:(?:on|out|going out|due|happening|for|bins?)\s+)?"
    r"(?:for\s+)?(tomorrow|tonight|today|this week|next week)(?:\s+then)?\s*[?!.]*",
    re.IGNORECASE)
# Words people use for each kind of bin (the category, or words in the bin's own label)
_BIN_WORDS = {
    "recycling": r"recycl\w*|blue",
    "general": r"rubbish|general|landfill|household|refuse|black|residual|trash|garbage",
    "food": r"food|caddy|kitchen",
    "garden": r"garden|green waste|grass",
    "glass": r"glass|bottles?|jars?",
    "paper": r"paper|cardboard|card",
}


def _upcoming(db: Session, user: User) -> list[tuple[date, list[dict]]]:
    """Their reminded collections from the first one that's still to come (today until 7am)."""
    from app.services.signup import first_showable_day

    first = first_showable_day()
    return [(d, b) for d, b in effective_collections(db, user).items() if d >= first]


def collection_answer(db: Session, user: User, text: str) -> Reply | None:
    """A genuine question about their collections, answered from their own calendar: the next
    collection, what goes out tomorrow or this week, or when a particular bin is next.
    Returns None for anything else."""
    t = text.strip().replace("\u2019", "'")  # WhatsApp's curly apostrophe: "What’s on tomorrow?"
    bare = _BARE_TIME_RE.fullmatch(t)
    if not (bare or (_ASK_RE.search(t) and _TOPIC_RE.search(t))) or _NOT_A_QUESTION_RE.search(t):
        return None
    days = _upcoming(db, user)
    tail = (f" I'll remind you at {_clock(user.reminder_time)} {_when(user)}."
            if user.status == UserStatus.active else "")
    if not days:
        return Reply("I don't have any collections coming up for you yet. Tap Settings to check "
                     "your bins.", buttons=[SETTINGS_BUTTON])

    def fmt(d: date) -> str:
        return d.strftime("%a %-d %b")

    low = t.lower()
    for cat, rx in _BIN_WORDS.items():  # a particular bin
        if not re.search(rf"\b({rx})\b", low):
            continue
        for d, bins in days:
            hit = [bin_tag(b) for b in bins
                   if b["category"] == cat or re.search(rf"\b({rx})\b", b["label"].lower())]
            if hit:
                return Reply(f"{_join(hit)}: next out on {fmt(d)}.{tail}")
        from app.services.signup import bins_out

        for b in bins_out(db, user):  # on their list, just not reminded about
            if b.category == cat or re.search(rf"\b({rx})\b", b.label.lower()):
                if not b.enabled:
                    return Reply(f"You've turned off reminders for {b.label}. Tap Settings, then "
                                 "My bins, to turn them back on.", buttons=[SETTINGS_BUTTON])
                if b.daily:
                    return Reply(f"{b.label} goes out every day, so I don't send reminders for it.")
        return Reply("I don't have that bin on your calendar. Tap Settings, then My bins, to see "
                     "the ones I remind you about.", buttons=[SETTINGS_BUTTON])
    today = datetime.now(ZoneInfo(get_settings().timezone)).date()
    if re.search(r"\b(tomorrow|tonight)\b", low):  # tonight: what goes out tonight, for tomorrow
        on = dict(days).get(today + timedelta(days=1))
        if on:
            return Reply(f"Tomorrow ({fmt(today + timedelta(days=1))}): "
                         f"{_join([bin_tag(b) for b in on])}.{tail}")
        d, bins = days[0]
        return Reply(f"Nothing tomorrow. Next up: {_join([bin_tag(b) for b in bins])} on {fmt(d)}.")
    if re.search(r"\bthis week\b", low):
        week = [(d, b) for d, b in days if d <= today + timedelta(days=6 - today.weekday())]
        if week:
            return Reply("This week: " + "; ".join(
                f"{_join([bin_tag(b) for b in bins])} on {fmt(d)}" for d, bins in week) + "." + tail)
        d, bins = days[0]
        return Reply(f"Nothing more this week. Next up: {_join([bin_tag(b) for b in bins])} on "
                     f"{fmt(d)}.")
    if re.search(r"\bnext week\b", low):
        start = today + timedelta(days=7 - today.weekday())
        week = [(d, b) for d, b in days if start <= d < start + timedelta(days=7)]
        if week:
            return Reply("Next week: " + "; ".join(
                f"{_join([bin_tag(b) for b in bins])} on {fmt(d)}" for d, bins in week) + "." + tail)
        d, bins = days[0]
        return Reply(f"Nothing next week. Next up: {_join([bin_tag(b) for b in bins])} on {fmt(d)}.")
    if re.search(r"\btoday\b", low):
        on = dict(days).get(today)
        if on:
            return Reply(f"Today ({fmt(today)}): {_join([bin_tag(b) for b in on])}.")
        d, bins = days[0]
        return Reply(f"Nothing today. Next up: {_join([bin_tag(b) for b in bins])} on {fmt(d)}.{tail}")
    if _LIST_RE.search(low):  # "remind me of my dates", "what's my schedule?"
        lines = [f"{fmt(d)}: {_join([bin_tag(b) for b in bins])}" for d, bins in days[:4]]
        return Reply("Your next collections:\n" + "\n".join(lines) + ("\n" + tail.strip() if tail else ""))
    d, bins = days[0]
    return Reply(f"Next up: {_join([bin_tag(b) for b in bins])} on {fmt(d)}.{tail}")


def _bin_phrase(db: Session, user: User, text: str) -> Reply | None:
    t = re.sub(r"[.!?]+$", "", text.strip())
    for rx, order in _PHRASE_RES:
        m = rx.match(t)
        if not m:
            continue
        word, ref = (m.group(2), m.group(1)) if order == "swap" else (m.group(1), m.group(2))
        on = word.lower() == "on"
        ref = re.sub(r"\s+(bin|bins|caddy|box)$", "", ref.strip(), flags=re.IGNORECASE)
        bins = _user_bins(db, user)
        hits = _find_bin(bins, ref) if bins else []
        if len(hits) == 1:
            return _set_bin(db, user, hits[0], on)
        if order is None and rx is _PHRASE_RES[2][0] and not hits:
            return None  # "no thanks", "stop please": not about a bin (STOP still works)
        return bins_menu(db, user)
    return None


# Someone asking how to pass Binjamin on, in their own words. Only first-person intent counts
# ("how can I", "I'd like to"), so "my neighbour shared it with me" or "who referred me?" don't.
WANTS_SHARE_RE = re.compile(
    r"\b(how (can|do|could|would|should) (i|we)|can (i|we)|could (i|we)|may i|"
    r"i'?d (like|love) to|i would (like|love) to|i want to|we want to|want to|wanna|"
    r"where (can|do) i|is there a way to|what'?s the best way to)\b"
    r"[^.?!]{0,40}?\b(refer|recommend|share|invite|pass (you|this|it|binjamin|binji) on|"
    r"tell (\w+ ){0,3}about (you|binjamin|binji|this|it)|send (you|binjamin|binji|this|it) to)",
    re.IGNORECASE)


def _command(db: Session, user: User, text: str) -> Reply | None:
    """Typed shortcuts and taps. Returns the reply, or None if the message isn't one of them."""
    t = text.strip()
    if _TAP_RE.match(t):
        return _tap(db, user, t)
    words = t.upper().split()
    if not words:
        return None
    head, rest = words[0], " ".join(words[1:])
    if head == "XMAS" and rest.startswith("PREVIEW"):
        preview = xmas_preview(user, rest)
        if preview is not None:
            return preview
    if head in ("SHARE",) and len(words) == 1:
        return share_reply()
    if WANTS_SHARE_RE.search(t):  # "How can I refer you?": the same as typing "share"
        return share_reply()
    if head in ("SETTINGS", "MENU", "HELP", "CHANGE") and len(words) == 1:
        return settings_menu(db, user)
    if head == "BINS" and len(words) == 1:  # hidden alias
        return bins_menu(db, user)
    if head in ("OFF", "ON") and rest:  # hidden aliases: OFF 2, ON garden
        bins = _user_bins(db, user)
        hits = _find_bin(bins, rest)
        return _set_bin(db, user, hits[0], head == "ON") if len(hits) == 1 else bins_menu(db, user)
    if head == "TIME":
        hhmm = parse_time(rest, ReminderMode.night_before) if rest else None
        if hhmm and not _evening_ok(hhmm):
            return _evening_only(user)
        if not hhmm:
            return Reply("I didn't catch that time. Try TIME 7pm or TIME 18:30, or pick one below.",
                         list_button="Pick a time", sections=time_menu(user).sections)
        return _set_time(db, user, user.reminder_mode, hhmm)
    if head == "MORNING":  # reminders only ever come the evening before
        return _evening_only(user)
    if head in ("EVENING", "NIGHT") or words[:2] == ["DAY", "BEFORE"]:
        arg = " ".join(words[2:]) if words[:2] == ["DAY", "BEFORE"] else rest
        hhmm = parse_time(arg, ReminderMode.night_before) if arg else _DEFAULT_TIME[ReminderMode.night_before]
        if not hhmm or not _evening_ok(hhmm):
            return Reply("I didn't catch that time. Try EVENING 7pm.")
        return _set_time(db, user, ReminderMode.night_before, hhmm)
    asked = _time_request(t)  # "Reminder, set to evening before 7pm"
    if asked:
        if not _evening_ok(asked):
            return _evening_only(user)
        return _set_time(db, user, ReminderMode.night_before, asked)
    from app.services import own_days, xmas_lists

    return (own_days.said(db, user, t) or xmas_lists.holiday_reply(db, user, t) or collection_answer(db, user, t)
            or _bin_phrase(db, user, t))


# Asking for a different reminder time in their own words. Needs a word about the reminder
# or changing it, and one clear time ("7pm", "18:30", "at 7"), so "what time do they come?"
# or "bins went out at 7am" don't change anything.
_TIME_ASK_RE = re.compile(r"\b(remind\w*|set|change|move|switch|make it|can you|could you|"
                          r"please|evening|night before|day before|instead)\b", re.IGNORECASE)
_TIME_IN_TEXT_RE = re.compile(r"\b(\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)|\d{1,2}[:.]\d{2}|"
                              r"(?<=at )\d{1,2})\b", re.IGNORECASE)
_TIME_NOT_RE = re.compile(r"\b(what time|when do|when does|when will|came|come|collected|went|"
                          r"picked up|lorry|truck)\b", re.IGNORECASE)


def _time_request(text: str) -> str | None:
    if not _TIME_ASK_RE.search(text) or _TIME_NOT_RE.search(text):
        return None
    times = {m.group(1) for m in _TIME_IN_TEXT_RE.finditer(text)}
    if len(times) != 1:
        return None
    return parse_time(times.pop(), ReminderMode.night_before)


# When Binjamin doesn't understand: these take turns (per person), then a pointer to Settings.
NOT_UNDERSTOOD = ("I'm afraid that's beyond my bin grade. I'm just here for the rubbish!",
                  "I'm just a humble bin butler. Rubbish is my speciality!")
OPT_OUT_RE = re.compile(r"(please\s+)?(stop|unsubscribe|opt[ -]?out|cancel|end|quit|pause)"
                        r"(\s+(please|it|now|all|everything|messaging( me)?|texting( me)?|"
                        r"sending( me)?( messages)?|reminders|the reminders|my reminders))*"
                        r"(\s+please)?[\s.!]*", re.IGNORECASE)
FALLBACK_TAIL = "Tap Settings to change your bins or reminder time."
# Acknowledgements that need no reply at all (and aren't worth the team's attention).
ACK_RE = re.compile(r"(ok(ay|ey|ie|i)?|o\.k\.?|k+|alright|all right|cool|got it|noted|sure|fine|"
                    r"will do|roger|sounds good|no worries|np|yep|yup|kk)", re.IGNORECASE)
# A positive sign-off and nothing else: "Great", "All good", "Perfect, thanks!", "Lovely 👍".
# Gets a "You're welcome". Anything longer ("great, now I have to wait a week") isn't one.
_POSITIVE_WORD = (r"(thanks|thank you|thank u|thx|ty|cheers|ta|great|perfect|brilliant|lovely|amazing|"
                  r"awesome|fab|fantastic|superb|excellent|nice|nice one|good|all good|all sorted|all set|"
                  r"sorted|(that'?s|thats) (great|perfect|brilliant|lovely|amazing|good|fab))")
POSITIVE_RE = re.compile(rf"{_POSITIVE_WORD}( (so much|very much|a lot|loads|mate|binjamin|binji|"
                         rf"{_POSITIVE_WORD}))*", re.IGNORECASE)
YOURE_WELCOME = "You're welcome! \U0001F44B"


def is_positive(text: str) -> bool:
    """'Great', 'All good!', 'Perfect, thanks 👍': a happy sign-off, worth a 'You're welcome'."""
    words = re.sub(r"[^\w\s']", " ", (text or "").strip())
    words = re.sub(r"\s+", " ", words).strip()
    return bool(words) and bool(POSITIVE_RE.fullmatch(words))


def is_ack(text: str) -> bool:
    """'Ok', 'ok!', 'Got it 👍', or just emoji: an acknowledgement, not a question."""
    t = (text or "").strip()
    if t and not re.search(r"[A-Za-z0-9]", t):
        return True  # only emoji / punctuation
    words = re.sub(r"[^\w\s.']", " ", t).strip(" .!")
    return bool(ACK_RE.fullmatch(re.sub(r"\s+", " ", words)))
FALLBACK = f"{NOT_UNDERSTOOD[0]} {FALLBACK_TAIL}"
# The not-understood reply isn't sent straight away: people often type in bursts, and a reply to
# each half-sentence is spam. Binjamin waits until they've been quiet for FALLBACK_WAIT, answers
# the whole burst once (send_fallbacks, run by the worker), and at most once per FALLBACK_EVERY.
# Everything they send still goes to the team's inbox, so a person can pick it up.
FALLBACK_WAIT = timedelta(seconds=60)
FALLBACK_EVERY = timedelta(hours=24)
FALLBACK_STALE = timedelta(minutes=30)  # the worker was down: too late to answer, leave it


# Things people ask that Binjamin can't do, each with a reply that says so and points them the
# right way. (pattern, reply, tell the team?) The first match wins; {council} is their council.
_TOPICS = [
    (r"\b(missed|wasn'?t (collected|emptied|picked up)|weren'?t (collected|emptied)|"
     r"not (been )?(collected|emptied)|didn'?t (collect|empty|come)|never came|left my bin)\b",
     "Sorry about that. I can't report missed collections, but {council} can: search "
     "\"{council} missed bin collection\". I'll keep reminding you as normal.", True),
    (r"\b(bulky|sofa|couch|mattress|fridge|freezer|furniture|wardrobe|washing machine|"
     r"old (bed|table|chairs?)|large items?)\b",
     "Bulky items are collected by {council}, usually for a fee. I can't book that for you, but "
     "search \"{council} bulky waste\" to arrange it.", True),
    (r"\b(new bin|replacement bin|broken bin|stolen|lost (my |the )?bin|damaged bin|bin (is )?"
     r"(broken|cracked|missing)|extra bin|another bin|bigger bin)\b",
     "New and replacement bins come from {council}. Search \"{council} new bin\" to request one.",
     True),
    (r"\b(christmas|xmas|easter|bank holidays?|new year|boxing day)\b",
     "When {council} moves collections for a bank holiday, I'll message you the new day.", True),
    (r"\b(tip|dump|recycling cent(re|er)|household waste (site|cent(re|er)))\b",
     "Tips and recycling centres are run by {council}. Search \"{council} recycling centre\" for "
     "opening times.", True),
    (r"\b(can i (recycle|put)|what (goes|can go) in|which bin (does|do|for)|where does .+ go|"
     r"is .+ recyclable|recycle (this|it)|goes in which bin)\b",
     "I don't know {council}'s rules for every item, sorry. Search \"{council} what goes in my "
     "bin\" for the full list.", True),
    (r"\b(weather|forecast|rain|raining|sunny|temperature)\b",
     "I'm a bin butler, not a weatherman! I can only help with your bins.", False),
    (r"\b(council tax|energy|electricity|gas bill|broadband|insurance|mortgage|water bill|bills?)\b",
     "That's beyond my bin grade, sorry. I can only help with your bin collections.", True),
    (r"^(no thanks|no thank you|no ta)\b", "No problem!", False),
    # Thanks inside a longer message, but not a sarcastic one ("thanks, now I have to wait a week")
    (r"^(?!no\b)(?!.*\b(but|now|wait|still|again|not|never|wrong|late|useless|annoying|ugh)\b)"
     r".*\b(thanks|thank you|thank u|cheers)\b",
     "You're welcome! \U0001F44B", False),
    (r"^(hi|hello|hey|hiya|morning|evening|afternoon|yo)\b[\s!.]*$",
     "Hi! I'll message you the evening before your next collection. Ask me \"when's my next "
     "collection?\" any time.", False),
    (r"\b(who are you|what are you|what is this|what's this|who is this|are you (a )?(bot|real|human))\b",
     "I'm {brand}, by {parent}. I message you the evening before bin day with which bins to "
     "put out.", False),
]


def topic_reply(user: User, text: str) -> tuple[str, bool] | None:
    """A tailored "can't help with that, but…" for things people commonly ask, or None.
    Returns (reply, whether the team inbox should see it)."""
    s = get_settings()
    council = (user.property.council.name if user.property and user.property.council else
               "your council")
    from app.services import xmas_lists

    low = text.strip().lower()
    christmas = xmas_lists.about_christmas(low)
    for rx, reply, tell in _TOPICS:
        if christmas and "christmas" in rx:
            continue  # a tree, or wrapping paper: a line about moved days isn't an answer
        if re.search(rx, low):
            return reply.format(council=council, brand=s.brand_name, parent=s.parent_name), tell
    return None


def fallback_text(db: Session, user: User) -> str:
    """The not-understood reply, alternating between the two lines for each person."""
    n = db.scalar(select(func.count()).select_from(ChangeLog).where(
        ChangeLog.scope == "user", ChangeLog.scope_id == user.id,
        ChangeLog.kind == "fallback_sent")) or 0
    return f"{NOT_UNDERSTOOD[n % len(NOT_UNDERSTOOD)]} {FALLBACK_TAIL}"


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=ZoneInfo("UTC"))


def send_fallbacks(db: Session, now_utc: datetime | None = None) -> int:
    """Answer bursts of messages Binjamin didn't understand, once each, after the person has been
    quiet for FALLBACK_WAIT. Stays quiet when something they sent since got a proper answer, when
    the team is talking to them, or when they already had a fallback in the last FALLBACK_EVERY.
    Returns how many fallbacks went out."""
    from app.services import inbox

    if not get_settings().auto_fallback_reply:  # the team answers these from Slack
        return 0
    now = now_utc or datetime.now(ZoneInfo("UTC"))
    rows = db.scalars(select(ChangeLog).where(
        ChangeLog.scope == "user", ChangeLog.kind == "unrecognised",
        ChangeLog.detected_at >= now - FALLBACK_STALE)).all()
    pending: dict[str, list[ChangeLog]] = {}
    for r in rows:
        if (r.diff or {}).get("pending"):
            pending.setdefault(r.scope_id, []).append(r)
    sent = 0
    for user_id, burst in pending.items():
        first = min(_aware(r.detected_at) for r in burst)
        if now - max(_aware(r.detected_at) for r in burst) < FALLBACK_WAIT:
            continue  # still typing
        for r in burst:
            r.diff = {k: v for k, v in r.diff.items() if k != "pending"}
        user = db.get(User, user_id)
        if user is None or not user.phone_e164:
            continue
        phone = user.phone_e164
        answered = db.scalar(select(Outbox.id).where(
            Outbox.to_phone == phone, Outbox.kind == "reply", Outbox.created_at >= first))
        recent = db.scalar(select(ChangeLog.id).where(
            ChangeLog.scope == "user", ChangeLog.scope_id == user_id,
            ChangeLog.kind == "fallback_sent", ChangeLog.detected_at >= now - FALLBACK_EVERY))
        if answered or recent or inbox.in_conversation(db, phone):
            continue
        send_reply(db, phone, fallback_text(db, user), kind="reply", buttons=[SETTINGS_BUTTON])
        db.add(ChangeLog(scope="user", scope_id=user_id, kind="fallback_sent",
                         diff={"messages": len(burst)}, detected_at=now))
        sent += 1
    db.commit()
    return sent


DELETE_CONFIRM = ("This deletes your account for good: your number, address, bins and reminders. "
                  "You'll stop getting reminders straight away. Sure?")
DELETED = ("Done. Your account and everything we held about you is deleted, and you won't hear "
           "from us again. You can sign up again any time.")
# Our own testers only (services/kept_invites.py): the line above wouldn't be true
DELETED_BUT_INVITES = ("Done. Your account is deleted, apart from your invites: they'll be back when you "
                       "sign up again on this number.")


def _erase(db: Session, user: User, phone: str, text: str) -> str | None:
    """DELETE (or Settings → Delete my data) asks first; DELETE YES or the button deletes the
    account there and then (right to erasure). Returns the reply text, or None."""
    t = text.strip()
    words = t.upper().split()
    if t == "menu:delete" or words in (["DELETE"], ["DELETE", "MY", "DATA"], ["DELETE", "ME"]):
        send_reply(db, phone, DELETE_CONFIRM, kind="reply",
                   buttons=[("menu:delete_yes", "Yes, delete it"), ("menu:settings", "No, keep it")])
        db.commit()
        return DELETE_CONFIRM
    if t == "menu:delete_yes" or words == ["DELETE", "YES"]:
        from app.services import kept_invites
        from app.services.retention import delete_account

        done = DELETED_BUT_INVITES if kept_invites.put_by(db, user) else DELETED
        send_reply(db, phone, done, kind="reply")
        analytics.track(user, "account_deleted", via="whatsapp")
        delete_account(db, user)  # also removes the messages we sent, this one included
        db.commit()
        return done
    return None


def handle_inbound(db: Session, phone: str, text: str) -> str:
    """Replies to a user's message or tap: the sign-up hi ("start my reminders <code>"), DONE /
    SNOOZE / WRONG / STOP / START, the settings menus (taps, or "settings"), and typed shortcuts
    (TIME 4pm, EVENING 7pm, "turn off garden"). Returns the reply text."""
    hi = _handle_hi(db, phone, text)
    if hi:
        if hi[1] != "welcome":  # the welcome went out already, as its separate messages
            send_reply(db, phone, hi[0], kind=hi[1])
        u = db.scalar(select(User).where(User.phone_e164 == phone))
        if u:
            u.last_active_at = datetime.now(ZoneInfo("UTC"))
        db.commit()
        return hi[0]
    from app.services import inbox

    if inbox.enabled() and inbox.wants_human(text) and ":" not in text.split(" ")[0]:
        # "Talk to a human": straight to the team inbox, from anyone, at any step
        send_reply(db, phone, inbox.HANDED_OVER, kind="reply")
        db.commit()
        inbox.post(db, phone, text, "human")
        analytics.track(db.scalar(select(User.id).where(User.phone_e164 == phone)),
                        "asked_for_human")
        return inbox.HANDED_OVER
    user = db.scalar(select(User).where(User.phone_e164 == phone))
    from app.services import wa_signup

    if wa_signup.wants(user):  # not signed up yet: sign up right here in WhatsApp
        return wa_signup.handle(db, phone, text, user) or ""
    if wa_signup.REF_RE.search(text) and "invited by a neighbour" in text.lower():
        # Someone already signed up tapped an invite (their own, or a friend's)
        msg = _already_invited(user, wa_signup.REF_RE.search(text).group(1))
        send_reply(db, phone, msg, kind="reply")
        db.commit()
        return msg
    if text.startswith(wa_signup.P):
        # A button from the sign-up messages, tapped after they'd already signed up: nothing to
        # do, and it's not a message for the team
        msg = 'You\'re already signed up \U0001F44D Message "settings" to change anything.'
        send_reply(db, phone, msg, kind="reply")
        db.commit()
        return msg
    if re.search(r"/r/[A-Za-z0-9_-]{4,12}\b", text) and len(text.split()) <= 3:
        # They sent us a share link (probably their own, to try it): not one for the team
        msg = ("That's a share link \U0001F44D Send it to friends and neighbours, or pop it in your "
               "street's group chat, and they can sign up from it.")
        send_reply(db, phone, msg, kind="reply")
        db.commit()
        return msg
    if is_hi(text) and user.status == UserStatus.stopped:  # the sign-up hi from a paused account
        reply = _resume(db, user)
        send_reply(db, phone, reply.text, kind="reply")
        db.commit()
        return reply.text
    if is_hi(text) and user.status == UserStatus.active:  # the sign-up hi, sent twice
        msg = 'Your reminders are already on. Message "settings" to change them.'
        send_reply(db, phone, msg, kind="reply")
        db.commit()
        return msg
    if text.startswith(wa_signup.REACT):  # an emoji reaction from someone signed up: no reply
        return ""
    user.last_active_at = datetime.now(ZoneInfo("UTC"))
    if text.strip() == "menu:wrong":  # "Wrong collection day" in the settings menu
        text = "WRONG"
    erase = _erase(db, user, phone, text)
    if erase:
        return erase
    if OPT_OUT_RE.fullmatch(text.strip()):
        text = "STOP"  # every way of saying stop works, as WhatsApp expects
    from app.services import xmas_lists

    family = xmas_lists.handle(db, user, phone, text)  # "Send me their postcode"
    if family is not None:
        return family
    words = text.strip().upper().split()
    cmd = words[0] if words else ""
    last = db.scalar(
        select(Reminder).where(Reminder.user_id == user.id, Reminder.status == ReminderStatus.sent)
        .order_by(Reminder.sent_at.desc())
    )
    # The latest reminder that reached them, whatever they did with it (Done / Snooze / Wrong on
    # an older message still mean that collection)
    latest = last or db.scalar(
        select(Reminder).where(Reminder.user_id == user.id, Reminder.sent_at.is_not(None))
        .order_by(Reminder.sent_at.desc()))
    reply = None
    to_inbox = None  # posted to the team's Slack inbox after replying (services/inbox.py)
    if cmd not in ("STOP", "START", "DONE", "SNOOZE", "WRONG") or len(words) > 1:
        reply = _command(db, user, text)
    if reply is not None:
        to_inbox = reply.team or None
    elif cmd == "STOP":
        reply = _pause(db, user)
    elif cmd == "START":
        reply = _resume(db, user)
    elif cmd == "DONE" and last:
        last.status = ReminderStatus.done
        last.reply = "done"
        reply = Reply(done_text(_today_london()))
    elif cmd == "DONE" and latest is not None and latest.status == ReminderStatus.snoozed:
        # Done after Snooze, before the nudge came: done, and the nudge is called off
        latest.status, latest.reply = ReminderStatus.done, "done"
        for r in db.scalars(select(Reminder).where(
                Reminder.user_id == user.id, Reminder.collection_date == latest.collection_date,
                Reminder.status == ReminderStatus.scheduled)):
            r.status = ReminderStatus.cancelled
        reply = Reply("Nice one. I'll be in touch before the next one.")
    elif cmd == "DONE" and len(words) == 1 and db.scalar(
            select(Reminder.id).where(Reminder.user_id == user.id,
                                      Reminder.status == ReminderStatus.done)):
        # Done tapped again on an old reminder (the buttons stay tappable): nothing left to do
        reply = Reply("Already sorted \U0001F44D I'll be in touch before the next one.")
    elif cmd == "SNOOZE" and last:
        last.status = ReminderStatus.snoozed
        last.reply = "snooze"
        db.add(Reminder(user_id=user.id, collection_date=last.collection_date, bins=last.bins,
                        send_at=datetime.now(ZoneInfo("UTC")) + timedelta(hours=2)))
        reply = Reply("No problem, I'll nudge you again in 2 hours.")
    elif cmd == "SNOOZE" and len(words) == 1 and latest is not None \
            and latest.status == ReminderStatus.snoozed:
        reply = Reply("Already snoozed: I'll nudge you again soon.")
    elif cmd == "WRONG" and latest is not None:
        last = latest
        # A vote against the round's calendar: the monitor's dispute job (split.py) asks the
        # council about more homes on the street and splits the round if it's really two.
        last.reply = "wrong"
        if user.property:
            db.add(ChangeLog(scope="round", scope_id=user.property.round_key, kind="wrong_day",
                             diff={"user_id": user.id,
                                   "collection_date": last.collection_date.isoformat()}))
        # Their vote goes to the dispute check above; meanwhile they fix their own day in the
        # chat (a resident sees the lorry: their day wins, override_rule).
        reply = wrong_day_menu(db, user, last)
        to_inbox = "wrong_day"
    elif is_positive(text):  # "Great", "All good", "Perfect, thanks": nothing for the team
        reply = Reply(YOURE_WELCOME)
    elif is_ack(text):
        # "Ok", "👍", "got it": nothing to answer, nothing for the team. A reply would only annoy.
        db.commit()
        return ""
    else:
        # Kept so we can see what people ask for that we don't handle yet. Deleted after
        # UNRECOGNISED_KEEP_DAYS by the worker (purge_unrecognised, daily).
        note = ChangeLog(scope="user", scope_id=user.id, kind="unrecognised",
                         diff={"text": text.strip()[:1000]})
        db.add(note)
        if inbox.in_conversation(db, phone):
            # The team is talking to them: this goes to the team, not the usual menu
            db.commit()
            inbox.post(db, phone, text, "unrecognised")
            return ""
        topic = topic_reply(user, text)
        analytics.track(user, "message_not_understood", pointed_elsewhere=topic is not None)
        if topic is not None:  # something we can't do, but can point them the right way
            reply = Reply(topic[0])
            to_inbox = "unrecognised" if topic[1] else None
        else:
            # No reply yet: send_fallbacks answers once they've stopped typing (see FALLBACK_WAIT)
            note.diff = {**note.diff, "pending": True}
            db.commit()
            inbox.post(db, phone, text, "unrecognised")
            return ""
    if cmd in ("DONE", "SNOOZE", "WRONG") and len(words) == 1 and latest is not None:
        analytics.track(user, "reminder_replied", reply=cmd.lower())
    if cmd in ("DONE", "SNOOZE") and last and len(words) == 1:
        # The reminder's template couldn't carry the referral news: it rides on this reply.
        news = referral_news(db, user)
        if news:
            reply.text = f"{reply.text}\n\n{news[0]}"
            _mark_announced(news[1], datetime.now(ZoneInfo("UTC")))
    send_reply(db, phone, reply.text, kind="reply", buttons=reply.buttons,
               list_button=reply.list_button, sections=reply.sections)
    if reply.xmas_preview:
        arm, segment, day = reply.xmas_preview
        _send_all(db, phone, xmas_lists.preview(db, user) if arm == "list"
                  else xmas_messages(db, user, arm, segment, day), asked=True)
    if reply.share:
        analytics.track(user, "share_message_sent", trigger="asked")
        real = get_provider().name == "meta"
        import time as _time
        if real:
            _time.sleep(0.7)
        send_message(db, phone, share_message(user), kind="share", asked=True)
        if re.sub(r"\D", "", get_settings().meta_display_number):
            if real:
                _time.sleep(0.7)
            send_contact(db, phone, binjamin_card(), kind="share_card", asked=True)
    if cmd == "DONE" and last and len(words) == 1:
        if in_xmas_test(user, _today_london()):
            xmas_after_done(db, user, phone, _today_london())  # instead of the usual share nudge
        else:
            share_after_done(db, user, phone)
    db.commit()
    if to_inbox:
        inbox.post(db, phone, text, to_inbox)
    return reply.text
