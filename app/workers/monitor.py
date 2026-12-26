"""
Stage 2: the monitor agent.

Four jobs, run by the worker process (see app/workers/main.py):
  health_check()   daily   one probe per council adapter; flips status, logs breakage
  refresh_stale()  hourly  re-fetch rounds older than REFRESH_INTERVAL_DAYS (tighter
                           before bank holidays); diff; rebuild reminders; tell users
  dispatch()       minute  send reminders that are due
  resolve_disputes() daily probe rounds neighbours contradicted; split the ones that are
                           really two rounds (split.py)
"""
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select

from app.adapters.base import unreachable
from app.adapters.registry import BLOCKED
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    BinType,
    ChangeLog,
    CollectionEvent,
    Council,
    CouncilStatus,
    Property,
    Snapshot,
    User,
    UserStatus,
)
from app.providers.messaging import send_message, send_template_message, uses_template
from app.services import signup, split
from app.services.reminders import _join, dispatch_due, rebuild_reminders
from app.services.verify import rescue_round, verify_round
from app.services.schedule import (PROJECT_AHEAD, last_regular_dates, lapsed_bins, project_round,
                                   publishes_next_only, refresh_round, representative_for)

log = logging.getLogger(__name__)

# England & Wales bank holidays that move collections. Extend from gov.uk/bank-holidays.
BANK_HOLIDAYS = [
    date(2026, 12, 25), date(2026, 12, 28), date(2027, 1, 1), date(2027, 1, 4), date(2027, 3, 26), date(2027, 3, 29),
    date(2027, 5, 3), date(2027, 5, 31), date(2027, 8, 30), date(2027, 12, 27), date(2027, 12, 28),
]


def near_bank_holiday(today: date, window_days: int) -> bool:
    return any(0 <= (h - today).days <= window_days for h in BANK_HOLIDAYS)


NEXT_ONLY_REFRESH_DAYS = 2


def refresh_stale(db: Session, today: date | None = None) -> dict:
    """Re-fetch rounds whose last good snapshot is older than the interval."""
    s = get_settings()
    today = today or date.today()
    interval = timedelta(days=s.refresh_interval_days)
    if near_bank_holiday(today, s.refresh_window_days_before_holiday):
        interval = timedelta(days=2)  # councils publish holiday changes late; poll harder
    cutoff = datetime.now(timezone.utc) - interval

    last_ok = (
        select(Snapshot.round_key, func.max(Snapshot.fetched_at).label("at"))
        .where(Snapshot.ok.is_(True)).group_by(Snapshot.round_key).subquery()
    )
    stale_keys = set(db.scalars(select(last_ok.c.round_key).where(last_ok.c.at < cutoff)).all())
    # Rounds fetched ahead for neighbours (services/prefetch.py) that nobody has joined yet
    # aren't worth re-checking every week: they're refreshed once someone signs up there.
    joined = set(db.scalars(select(Property.round_key).join(User, User.property_id == Property.id)).all())
    by_resident = set(db.scalars(select(Snapshot.round_key).where(Snapshot.source != "prefetch")).all())
    stale_keys = {k for k in stale_keys if k in joined or k in by_resident}
    # A council that publishes only each bin's next date tells us nothing about the one after
    # until we ask again. Weekly is too slow for that: someone who joined on collection day
    # would hear about next week's collection after its reminder was due. Check every 2 days.
    soon = datetime.now(timezone.utc) - timedelta(days=NEXT_ONLY_REFRESH_DAYS)
    for key, raw in db.execute(
            select(Snapshot.round_key, Snapshot.raw)
            .join(last_ok, (Snapshot.round_key == last_ok.c.round_key)
                  & (Snapshot.fetched_at == last_ok.c.at))
            .where(last_ok.c.at < soon, last_ok.c.at >= cutoff)).all():
        if key in joined and publishes_next_only(raw):
            stale_keys.add(key)
    # Rounds with users but no good snapshot at all.
    never = set(db.scalars(
        select(Property.round_key).join(User, User.property_id == Property.id)
        .where(User.status == UserStatus.active)
    ).all()) - set(db.scalars(select(last_ok.c.round_key)).all())

    # Rounds whose known dates are about to run out, refreshed weekly or not: ask again now
    # (Lambeth answered on collection day with that day as the latest date, and nobody
    # asked again for a week). At most every RETRY_DRY, so a council that's down isn't
    # hammered.
    running_out = _running_out(db, today)

    stats = {"checked": 0, "changed": 0, "failed": 0, "notified": 0, "projected": 0}
    for key in stale_keys | never | running_out:
        prop = representative_for(db, key)
        if (not prop or not prop.council or prop.council.status == CouncilStatus.unsupported
                or prop.council.gss_code in BLOCKED):
            if prop and key in running_out:  # can't ask the council: carry the pattern on
                stats["projected"] += keep_going(db, prop, today)
                db.commit()
            continue
        lapsed = lapsed_bins(db, key, today)
        res = refresh_round(db, prop)
        stats["checked"] += 1
        if res.error:
            stats["failed"] += 1
            # Council down, scraper broken or "no collections" for a round that had them:
            # carry its pattern forward so reminders don't just stop (see project_round).
            if key in running_out or key in stale_keys:
                # Southwark fails for some addresses and answers for the house next door: take
                # a neighbour's calendar first (as at sign-up), then carry the pattern on. A site that
                # isn't answering won't answer for the neighbours either.
                try:
                    if not unreachable(res.error) and rescue_round(db, prop, wide=True):
                        stats["rescued"] = stats.get("rescued", 0) + 1
                    db.commit()
                except Exception:  # noqa: BLE001 - a neighbour lookup must not stop the run
                    db.rollback()
                    log.exception("refresh_stale: neighbour fill failed for %s", key)
                stats["projected"] += keep_going(db, prop, today)
                db.commit()
            continue
        if lapsed:
            signup.restore_lapsed_bins(db, key, lapsed)
        # Bins the council has started listing since a resident joined (Glasgow showed two of
        # five bins at first): switch them on for those residents.
        if signup.add_new_bins(db, key):
            stats["bins_added"] = stats.get("bins_added", 0) + 1
        verify_round(db, prop)  # fill gaps from neighbours again (at most weekly)
        db.commit()
        if res.changed:
            stats["changed"] += 1
            stats["notified"] += _propagate_change(db, prop, res.diff)
        if key in running_out and _last_date(db, key) < today + RUNWAY:
            # It answered, but with nothing further ahead than before.
            stats["projected"] += keep_going(db, prop, today, ahead=RUNWAY)
            db.commit()
    db.commit()
    if stats["projected"]:
        log.warning("refresh_stale: projected %d dates for quiet rounds", stats["projected"])
    return stats


RUNWAY = timedelta(days=3)       # a round with users whose dates end sooner than this is re-asked
RETRY_DRY = timedelta(hours=6)   # ...at most this often


def _last_date(db: Session, key: str) -> date:
    return last_regular_dates(db, [key]).get(key, date.min)


def _running_out(db: Session, today: date) -> set[str]:
    keys = set(db.scalars(
        select(Property.round_key).join(User, User.property_id == Property.id)
        .where(User.status == UserStatus.active)).all())
    if not keys:
        return set()
    last = last_regular_dates(db, keys)
    tried = dict(db.execute(
        select(Snapshot.round_key, func.max(Snapshot.fetched_at))
        .where(Snapshot.round_key.in_(keys), Snapshot.source != "projected")
        .group_by(Snapshot.round_key)).all())
    cut = datetime.now(timezone.utc) - RETRY_DRY
    out = set()
    for k in keys:
        if k not in last or last[k] >= today + RUNWAY:
            continue  # no dates at all is the "never" path, or a resident's own rule
        t = tried.get(k)
        if t is not None and t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        if t is None or t < cut:
            out.add(k)
    return out


def keep_going(db: Session, prop: Property, today: date, ahead: timedelta | None = None) -> int:
    """Project the round forward if its dates end within `ahead` (default PROJECT_AHEAD)."""
    if _last_date(db, prop.round_key) >= today + (ahead or PROJECT_AHEAD):
        return 0
    return project_round(db, prop, today)


# A real move comes from a bank holiday. A "move" in any other week is more likely the council
# site changing how it shows dates (Nov-Dec 2026: 44 of 75 recorded moves were that, and about
# 24 residents were told a collection had moved when it hadn't). Those are held in Slack until a
# person ✅s them; reminders follow the new dates either way.
HOLIDAY_BEFORE = timedelta(days=3)   # councils sometimes bring a collection forward
HOLIDAY_AFTER = timedelta(days=12)   # ...and the knock-on runs about a week and a half after


def expected_move(m: dict) -> bool:
    """True when a move's old or new date is around a bank holiday."""
    for d in (date.fromisoformat(m["from"]), date.fromisoformat(m["to"])):
        if any(h - HOLIDAY_BEFORE <= d <= h + HOLIDAY_AFTER for h in BANK_HOLIDAYS):
            return True
    return False


def _move_line(db: Session, m: dict) -> tuple[str, str, str]:
    bt = db.get(BinType, m["bin_type_id"])
    return (bt.council_label if bt else "A bin",
            date.fromisoformat(m["from"]).strftime("%a %-d %b"),
            date.fromisoformat(m["to"]).strftime("%a %-d %b"))


def tell_move(db: Session, u: User, moved: list[dict]) -> None:
    """Tell one resident what moved: the change template when there is one, else free text."""
    lines = [_move_line(db, m) for m in moved]
    template = get_settings().meta_change_template
    if uses_template(template):
        # "{{1}} now goes out on {{2}} instead of {{3}}." Bins that moved together share a message: three
        # moved from the Tuesday to the Wednesday were three messages at once (Somerset, 26 Dec 2026).
        together: dict[tuple[str, str], list[str]] = {}
        for label, frm, to in lines:
            together.setdefault((frm, to), []).append(label)
        for (frm, to), labels in together.items():
            label = _join(labels)
            send_template_message(
                db, u.phone_e164, template, [label, to, frm],
                f"Heads up, your council moved a collection:\n{label}: {frm} -> {to}"
                "\nI've updated your reminders.", kind="change")
    else:
        send_message(db, u.phone_e164, "Heads up, your council moved a collection:\n"
                     + "\n".join(f"{label}: {frm} -> {to}" for label, frm, to in lines)
                     + "\nI've updated your reminders.", kind="change")


# Calendars are asked again at every hour, and a move found at 23:45 used to go out at 23:45. Dates and
# reminders change at once; the message waits for the morning, kept in the change's own row so a restart
# doesn't lose it.
DAY = range(8, 21)  # London hours a move is told in


def _waits(m: dict, now: datetime) -> bool:
    """Found at night, and the new day isn't this coming morning: then only a message now would be in time."""
    t = now.astimezone(ZoneInfo("Europe/London"))
    morning = t.date() + timedelta(days=t.hour >= DAY.stop)
    return t.hour not in DAY and date.fromisoformat(m["to"]) > morning


def _as_one(moves: list[dict]) -> list[dict]:
    """What several looks in one night come to: Tue -> Wed, then Wed -> Thu, is Tue -> Thu, and there and
    back again is nothing."""
    out: list[dict] = []
    for m in moves:
        before = next((o for o in out if o["bin_type_id"] == m["bin_type_id"] and o["to"] == m["from"]), None)
        if before:
            before["to"] = m["to"]
        else:
            out.append(dict(m))
    return [m for m in out if m["from"] != m["to"]]


def tell_waiting(db: Session, now: datetime | None = None) -> dict:
    """In the morning: the moves found overnight, to whoever was on the round when they were found. Once:
    a round is marked told before the first message goes."""
    now = now or datetime.now(timezone.utc)
    t = now.astimezone(ZoneInfo("Europe/London"))
    stats = {"rounds": 0, "told": 0}
    if t.hour not in DAY:
        return stats
    rounds: dict[str, list[ChangeLog]] = {}
    for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == "dates_changed",
                                                  ChangeLog.detected_at >= now - timedelta(days=2))
                          .order_by(ChangeLog.detected_at)).all():
        if (row.diff or {}).get("morning"):
            rounds.setdefault(row.scope_id, []).append(row)
    for key, rows in rounds.items():
        moves = _as_one([m for row in rows for m in row.diff["morning"]])
        # Not one that's gone again by now, or that the council's next answer changed
        moves = [m for m in moves if date.fromisoformat(m["to"]) >= t.date() and db.scalar(
            select(CollectionEvent.id).where(CollectionEvent.round_key == key,
                                             CollectionEvent.bin_type_id == m["bin_type_id"],
                                             CollectionEvent.date == date.fromisoformat(m["to"])).limit(1))]
        for row in rows:
            row.diff = {k: v for k, v in row.diff.items() if k != "morning"}
        db.commit()
        if not moves:
            continue
        stats["rounds"] += 1
        found = rows[0].detected_at
        found = found if found.tzinfo else found.replace(tzinfo=timezone.utc)
        for u in _round_users(db, key):
            joined = u.created_at if u.created_at.tzinfo else u.created_at.replace(tzinfo=timezone.utc)
            if u.phone_e164 and joined <= found:  # who joined since was given the new days
                tell_move(db, u, moves)
                stats["told"] += 1
                rows[-1].users_notified = (rows[-1].users_notified or 0) + 1
        db.commit()
    return stats


def _round_users(db: Session, round_key: str) -> list[User]:
    return db.scalars(
        select(User).join(Property, User.property_id == Property.id)
        .where(Property.round_key == round_key, User.status == UserStatus.active)
    ).all()


def _propagate_change(db: Session, prop: Property, diff: dict, now: datetime | None = None) -> int:
    """Rebuild reminders for everyone on the round and tell them what moved: straight away (in the
    morning if it's night: tell_waiting) around bank holidays, otherwise once someone ✅s it in Slack
    (see expected_move)."""
    now = now or datetime.now(timezone.utc)
    users = _round_users(db, prop.round_key)
    moved = diff.get("moved", [])
    sure = [m for m in moved if expected_move(m)]
    odd = [m for m in moved if not expected_move(m)]
    log_row = db.scalar(
        select(ChangeLog).where(ChangeLog.scope_id == prop.round_key,
                                ChangeLog.kind == "dates_changed")
        .order_by(ChangeLog.detected_at.desc())
    )
    later = [m for m in sure if _waits(m, now)] if log_row else []  # with no row there's nowhere to keep it
    at_once = [m for m in sure if m not in later]
    notified = 0
    for u in users:
        rebuild_reminders(db, u)
        if at_once and u.phone_e164:
            tell_move(db, u, at_once)
            notified += 1
    if log_row:
        if later:
            log_row.diff = {**(log_row.diff or {}), "morning": later}
        log_row.users_notified = notified
        if odd and any(u.phone_e164 for u in users):
            from app.services import inbox
            held = inbox.hold_move(db, prop, [_move_line(db, m) for m in odd], users)
            if held:
                log_row.diff = {**(log_row.diff or {}), "held": {**held, "moves": odd}}
    return notified


def approve_held_move(db: Session, ts: str, approver: str) -> str | None:
    """A ✅ on a held move in Slack: tell the round's residents now. Returns what to say in
    the thread, or None when that message isn't a held move."""
    since = datetime.now(timezone.utc) - timedelta(days=30)
    for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == "dates_changed",
                                                  ChangeLog.detected_at >= since)).all():
        held = (row.diff or {}).get("held") or {}
        if held.get("ts") != ts:
            continue
        if held.get("sent_by"):
            return ""  # already sent (a second ✅)
        n = 0
        for u in _round_users(db, row.scope_id):
            if u.phone_e164:
                tell_move(db, u, held["moves"])
                n += 1
        row.diff = {**row.diff, "held": {**held, "sent_by": approver or "?"}}
        row.users_notified = (row.users_notified or 0) + n
        db.commit()
        return f"Sent to {n} resident{'s' if n != 1 else ''} :white_check_mark: (approved by <@{approver}>)"
    return None


def health_check(db: Session) -> dict:
    """
    Probe each council adapter with one real property we already serve. A council with
    no users isn't probed here (services/lookup_check.py asks all of them), nor is one that blocks us.
    This can change a round's dates without anyone rebuilding reminders (it's 4am, and nobody's
    told): the :20 top-up puts what's booked right (reminders._put_right).
    """
    councils = db.scalars(
        select(Council).where(Council.adapter.is_not(None),
                              Council.status != CouncilStatus.unsupported)
    ).all()
    out = {"ok": 0, "broken": 0, "skipped": 0}
    for c in councils:
        prop = db.scalar(
            select(Property).join(User, User.property_id == Property.id)
            .where(Property.council_id == c.id, User.status == UserStatus.active)
            .order_by(Property.uprn.is_(None))  # prefer a home we can actually look up
        )
        if not prop or c.gss_code in BLOCKED:
            out["skipped"] += 1
            continue
        was = c.status
        res = refresh_round(db, prop)
        if res.error:
            out["broken"] += 1
        else:
            out["ok"] += 1
            if was == CouncilStatus.broken:
                db.add(ChangeLog(scope="council", scope_id=c.id, kind="adapter_recovered", diff={}))
    db.commit()
    return out


def resolve_disputes(db: Session) -> dict:
    out: dict[str, int] = {}
    for key in split.disputed_rounds(db):
        try:
            result = split.probe(db, key)["result"]
        except Exception as e:  # one broken round mustn't stop the rest, tonight or any night
            log.warning("resolve_disputes: probe failed for %s", key, exc_info=True)  # councils fail; not a bug
            db.rollback()
            result = "error"
            # Marks it probed, so it waits for a fresh vote instead of failing first every night.
            db.add(ChangeLog(scope="round", scope_id=key, kind="split_checked",
                             diff={"result": "error", "error": f"{type(e).__name__}: {e}"[:300]}))
            db.commit()
        out[result] = out.get(result, 0) + 1
    return out


def dispatch(db: Session) -> int:
    """Send due reminders, then ping the heartbeat (if set) so an outside monitor notices when
    reminders stop: the worker died, or every send in a run failed (expired Meta token, say).
    Failed sends are retried (and alerted on in Slack if they keep failing), but a run where
    nothing got through is still a bad run."""
    from app.services import reminders

    reminders.last_errors = 0
    try:
        sent = dispatch_due(db)
    except Exception:
        heartbeat(ok=False)
        raise
    heartbeat(ok=not (reminders.last_errors and not sent))
    return sent


def heartbeat(ok: bool) -> None:
    """Ping HEARTBEAT_URL (healthchecks.io style: the URL for a good run, URL + /fail for a bad
    one). A ping that can't get through is logged and never stops reminders."""
    url = get_settings().heartbeat_url
    if not url:
        return
    try:
        httpx.get(url.rstrip("/") + ("" if ok else "/fail"), timeout=10)
    except httpx.HTTPError as e:
        log.warning("heartbeat ping failed: %s", e)
