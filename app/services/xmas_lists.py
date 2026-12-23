"""
Christmas bin lists (Dec 2026). Someone who signs up over Christmas gets something worth passing
on: their road's bin days for the fortnight, as a message of its own to drop in the street chat.
It isn't an ad for Binjamin: the neighbours get their dates without tapping anything, and he's
one small line at the bottom.

  1. Street: the list follows 5 minutes after sign-up (send_due, every minute in the worker), then
     the family question. It goes by itself when every date in it agrees with the council's own
     Christmas page (agrees: Adnan's rule, 22 Dec). A council that only publishes the next date or
     two gets a list that says "so far". When they don't agree, or nobody has read the page, the
     list is held and becomes a job (jobs.py); the moment they agree it goes (release). Nobody has
     to tick anything.
  2. Family: "Off to family for Christmas? Send me their postcode". He looks the road up and sends
     the list back, by the same rule. If it's still held after two hours, it's in #binjamin-inbox for
     a person, because someone is waiting for an answer.

With LISTS_BY_PAGE off it's the way it was until 22 Dec: what can't be trusted (problems) waits for a
✅ in Slack, once its dates are confirmed (confident).

A wrong list would mislead a whole street, so nothing here ever fills in or guesses a date.
"""
import logging
import re
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import session_factory
from app.core.guard import allow
from app.models import (BinType, ChangeLog, CollectionEvent, Council, InboxReply, InboxThread, Outbox,
                        Snapshot, User, UserBinSetting, UserStatus)
from app.providers.messaging import send_reply
from app.services import analytics, geo, holidays, jobs, unasked, xmas_check
from app.services.normalize import bin_tag, describe_rule, is_daily

log = logging.getLogger(__name__)

FROM, TO = date(2026, 12, 22), date(2026, 12, 31)  # sign-ups on these days get it
ANSWER_UNTIL = date(2027, 1, 3)  # a family postcode still gets an answer until here
LAST_DAY = date(2027, 1, 9)  # the list runs to here: New Year moves ripple into that week
XMAS_EVE, XMAS_DAY, NEW_YEAR = date(2026, 12, 24), date(2026, 12, 25), date(2027, 1, 1)

STREET_AFTER = timedelta(minutes=5)  # Adnan's rule: the street list comes 5 minutes after sign-up

GIVE_UP = timedelta(hours=1)  # this long before WhatsApp stops delivering, a held list won't make it
ASK_ADNAN = timedelta(hours=2)  # a relative's postcode still held after this goes to a person

GOT = "xmas_welcome"  # ChangeLog kind, scope user: diff {"list": sent | held | waiting | none}
FAMILY_HELD = "xmas_family_held"  # ChangeLog kind, scope user: a relative's road that can't go yet
DRAFT = "bin_list_draft"  # ChangeLog kind, scope user: a list waiting for a ✅ in Slack
LIST_KIND, FAMILY_KIND = "xmas_list", "xmas_family"  # Outbox kinds

# Councils whose own online calendar already shows this Christmas's moved days (seen in our stored
# calendars on 22 Dec 2026: collections off their usual weekday between 22 Dec and 16 Jan). Any
# other council's list waits for a person, even if it looks fine: its calendar may just not
# mention Christmas.
SHOWS_CHRISTMAS = {
    "E06000054",  # Wiltshire
    "E09000006",  # Bromley
    "E07000223",  # Adur
    "E07000224",  # Arun
    "E09000003",  # Barnet
    "E07000067",  # Braintree
    "E09000005",  # Brent
    "E08000002",  # Bury
    "E06000056",  # Central Bedfordshire
    "E06000052",  # Cornwall
    "E09000008",  # Croydon
    "E08000017",  # Doncaster
    "E07000041",  # Exeter
    "E09000012",  # Hackney
    "E09000014",  # Haringey: its checker gives the usual day beside the moved one (seen 23 Dec 2026)
    "E07000089",  # Hart
    "E07000062",  # Hastings
    "E07000227",  # Horsham
    "E09000018",  # Hounslow
    "E09000024",  # Merton
    "E07000091",  # New Forest
    "E07000099",  # North Hertfordshire
    "E07000148",  # Norwich
    "E07000211",  # Reigate and Banstead
    "E06000045",  # Southampton
    "E07000240",  # St Albans
    "E07000214",  # Surrey Heath
    "E07000102",  # Three Rivers
    "E07000116",  # Tunbridge Wells
    "E07000216",  # Waverley
    "E06000040",  # Windsor and Maidenhead
}

# Street lists put in Slack for a person to check, at most this many a day. A busy day (the waitlist
# email goes to a couple of thousand people) would bury the family postcodes, where someone is
# waiting for an answer. Past this, a list that can't go by itself just isn't sent.
STREET_DRAFTS_A_DAY = 10

ON_IT = "On it. Give me a little while."
ASK_POSTCODE = "Lovely. What's their postcode?"
BAD_POSTCODE = "That doesn't look like a UK postcode. Try again, like E8 1AA."
FAMILY_INTRO = "Here you go. One for whoever's on bin duty."


def _today() -> date:
    return datetime.now(ZoneInfo("Europe/London")).date()


def _day(d: date) -> str:
    return d.strftime("%a %-d %b")


# ---- the words ---------------------------------------------------------------------------------

def _just_xmas_eve(days: dict[date, list[dict]] | None, today: date) -> bool:
    return set(in_window(days or {}, today)) == {XMAS_EVE}


def street_intro(road_name: str | None, today: date, late: bool = False,
                 so_far: dict[date, list[dict]] | None = None) -> str:
    """late: a person had to check it first, so it isn't part of the welcome any more. so_far: the
    dates, when the council only publishes the next one or two. It still sounds like Christmas,
    but never claims to be the whole of it."""
    bins = "Christmas bins" if today <= XMAS_DAY else "holiday bins"
    if so_far is not None:
        bins = "Christmas Eve bins" if _just_xmas_eve(so_far, today) else f"{bins} so far"
    whose = "the whole road's" if road_name else "the neighbours'"
    start = "I've written down" if late else "While I was there I wrote down"
    return f"{start} {whose} {bins}. Pop them in the street chat, someone always asks."


def family_line(today: date) -> str:
    if today <= XMAS_DAY:
        return "Off to family for Christmas? Send me their postcode and I'll do their bins too."
    return "Got family somewhere else? Send me their postcode and I'll do their bins too."


def list_text(road_name: str | None, days: dict[date, list[dict]], user: User, today: date,
              partial: bool = False) -> str:
    """The message people pass on: the dates, and one small line saying where they came from.
    partial: more dates are coming, so the title says "so far" and nobody takes it for all of them."""
    from app.services.reminders import _join, share_link

    when = "over Christmas" if today <= XMAS_DAY else "over the holidays"
    if partial:
        when = "on Christmas Eve" if _just_xmas_eve(days, today) else f"{when}, so far"
    title = f"{road_name} bins {when}" if road_name else f"Bins {when}"
    lines = [f"*{title}*"]
    lines += [f"{_day(d)}: {_join([bin_tag(b) for b in bins])}" for d, bins in in_window(days, today).items()]
    return "\n".join(lines) + f"\n\n\U0001F3A9 Courtesy of {get_settings().brand_name}: {share_link(user)}"


_ROAD = (r"road|street|lane|avenue|drive|close|crescent|way|terrace|gardens?|grove|hill|place|square|"
         r"rise|row|walk|mews|park|green|view|parade|broadway|embankment|esplanade|causeway|circus|"
         r"wharf|quay|path|vale|mount|common|end|fields?|meadows?|croft|garth|gate|yard|court")
_ROAD_RE = re.compile(rf"^(?!.*\b(house|flats?|apartments?|building|farm|cottages?|lodge)$).*\b({_ROAD})$", re.I)
_UNIT_RE = re.compile(r"^(flat|apartment|apt|unit|maisonette|studio|room)\b\s*[\w/-]*\s*", re.I)
_NUMBER_RE = re.compile(r"^\d+[A-Za-z]?(\s*[-/]\s*\d+[A-Za-z]?)?\s+")


def road(line: str | None) -> str | None:
    """'Elm Road' from an address: never the house number, name or flat. None when it doesn't
    clearly name a road ('Manor Farm, Chippenham')."""
    parts = [p.strip() for p in (line or "").split(",") if p.strip()]
    found, after_number = [], None
    for i, part in enumerate(parts):
        bare = _UNIT_RE.sub("", part).strip()
        numbered = bool(_NUMBER_RE.match(bare)) or (
            i > 0 and re.fullmatch(r"\d+[A-Za-z]?", parts[i - 1]) is not None)
        name = _NUMBER_RE.sub("", bare).strip()
        if not re.search(r"[A-Za-z]{3,}", name) or re.search(r"\d", name):
            continue  # a number on its own, or the postcode
        if _ROAD_RE.match(name):
            found.append(name)
        elif numbered and after_number is None:  # "12, The Shambles"
            after_number = name
    # "Kings Court, 12 High Street": the building comes first, the road after it
    streets = [n for n in found if not re.search(r"\b(court|gate|wharf|quay|yard|view|park)$", n, re.I)]
    name = (streets or found or [after_number])[0]
    if name and (name.isupper() or name.islower()):
        name = re.sub(r"[A-Za-z][A-Za-z']*", lambda m: m.group(0).capitalize(), name)
    return name or None


# ---- the dates ---------------------------------------------------------------------------------

def in_window(days: dict[date, list[dict]], today: date) -> dict[date, list[dict]]:
    """From tomorrow (today's bins have gone out) to LAST_DAY."""
    return {d: b for d, b in sorted(days.items()) if today < d <= LAST_DAY}


def own_days(db: Session, user: User) -> dict[date, list[dict]]:
    """The resident's own bins, as they confirmed them a moment ago."""
    from app.services.reminders import effective_collections

    return effective_collections(db, user)


def round_days(db: Session, round_key: str, today: date) -> dict[date, list[dict]]:
    """Everything a round's calendar holds, for a home nobody has signed up from."""
    from app.services.schedule import known_colour

    dates: dict[str, set[date]] = defaultdict(set)
    for e in db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == round_key,
                                                      CollectionEvent.date >= today)):
        dates[e.bin_type_id].add(e.date)
    out: dict[date, list[dict]] = defaultdict(list)
    for bt_id, ds in dates.items():
        if is_daily(describe_rule(sorted(ds))["days"]):
            continue  # nobody needs a list of every day
        bt = db.get(BinType, bt_id)
        for d in ds:
            out[d].append({"label": bt.council_label, "category": bt.category.value,
                           "colour": known_colour(db, bt, round_key)})
    return dict(sorted(out.items()))


def problems(db: Session, days: dict[date, list[dict]], council, round_key: str | None,
             today: date, user: User | None = None) -> list[str]:
    """Why this list can't go out without a person looking at it, in words for Slack. Empty: every
    date comes from a council whose calendar shows its Christmas changes, and none are missing."""
    shown = in_window(days, today)
    if not shown:
        return ["There are no dates for the next two weeks."]
    out = []
    name = council.name if council else "The council"
    if council is None or council.gss_code not in SHOWS_CHRISTMAS:
        out.append(f"{name}'s online calendar may not include its Christmas changes.")
    out += [f"It has a collection on {_day(d)}, which is probably wrong." for d in _closed(council) if d in shown]
    by_bin: dict[str, list[date]] = defaultdict(list)
    for d, bins in sorted(days.items()):
        for b in bins:
            by_bin[b["label"]].append(d)
    for label, ds in by_bin.items():
        if ds[-1] <= today:
            out.append(f"{label}: nothing after today is published yet, so it would be left out.")
        elif len(ds) < 2:
            out.append(f"{label}: only one date is published ({_day(ds[0])}), so later ones may be missing.")
        elif ds[-1] + min(b - a for a, b in zip(ds, ds[1:])) <= LAST_DAY:
            out.append(f"{label}: the dates stop at {_day(ds[-1])}, so later ones may be missing.")
    if user is not None and db.scalar(select(UserBinSetting.id).where(
            UserBinSetting.user_id == user.id, UserBinSetting.enabled.is_(True),
            UserBinSetting.override_rule.is_not(None))):
        out.append("They typed in or changed some of the days themselves.")
    if round_key and db.scalar(select(CollectionEvent.id).join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
                               .where(CollectionEvent.round_key == round_key, CollectionEvent.date > today,
                                      CollectionEvent.date <= LAST_DAY, Snapshot.source == "projected")):
        out.append("Some dates are worked out from the usual pattern, not published by the council.")
    return out


# Checked by hand against the council's own Christmas 2026 page, 22 Dec 2026: what its calendar
# shows is right, even for a round where no day moves.
CHECKED = {
    "E07000200",  # Babergh
    "E06000050",  # Cheshire West and Chester
    "E09000032",  # Wandsworth: only Fri 25 Dec and Fri 1 Jan move
    "E09000023",  # Lewisham: Mon 28 Dec and Mon 4 Jan are normal
    "E08000016", "E08000038",  # Barnsley (old and new code): blue bins paused 29 Dec to 8 Jan
    "E06000065",  # North Yorkshire
    "E09000009",  # Ealing: every round moves from Fri 25 Dec to Fri 15 Jan, and its lookup says so
    "E06000064",  # Westmorland and Furness
    "E06000059",  # Dorset: a day late from Fri 25 Dec to Sat 9 Jan, and its lookup says so
    "E06000043",  # Brighton and Hove: a day early to Christmas Eve, Fri 1 Jan on Sat 2 Jan
    "S12000026",  # Scottish Borders: Fri 25 Dec on Sun 27, Fri 1 Jan on Sun 3 (app/data/christmas)
}


# What the council's own Christmas 2026 notice says moves, for councils whose calendar we haven't
# seen a moved day in. A calendar that still has one of these usual days isn't confirmed.
NOTICES = {
    "E07000077": {date(2026, 12, 24), XMAS_DAY, NEW_YEAR},  # Uttlesford (each a day early; 1 -> 2 Jan)
    "E07000139": {date(2026, 12, 23), date(2026, 12, 24), XMAS_DAY, NEW_YEAR},  # North Kesteven, the same
    "E07000082": {XMAS_DAY, NEW_YEAR},  # Stroud: Mon 28 Dec and Mon 4 Jan instead
    "E06000047": {XMAS_DAY, NEW_YEAR},  # County Durham: Mon 28 Dec and Mon 4 Jan instead
}


def fits_notice(days: dict[date, list[dict]], moved: set[date]) -> bool:
    """None of the days that move are still in the calendar. Thu 24 Dec can also be a Friday round
    brought forward: that's only clear when the bin's other dates are on a different weekday."""
    by_bin: dict[str, list[date]] = defaultdict(list)
    for d, bins in days.items():
        for b in bins:
            by_bin[b["label"]].append(d)
    for ds in by_bin.values():
        for d in moved & set(ds):
            others = [x for x in ds if x != d]
            if d in (XMAS_DAY, NEW_YEAR) or not others or any(x.weekday() == d.weekday() for x in others):
                return False
    return True


def shows_a_move(days: dict[date, list[dict]]) -> bool:
    """Does this calendar itself have a bin off its usual day around Christmas? Then the council
    has already put its changes in."""
    by_bin: dict[str, list[date]] = defaultdict(list)
    for d, bins in sorted(days.items()):
        for b in bins:
            by_bin[b["label"]].append(d)
    return any((b - a).days % 7 and a <= date(2027, 1, 16) and b >= date(2026, 12, 24)
               for ds in by_bin.values() for a, b in zip(ds, ds[1:]))


def council_shows_moves(db: Session, council_id: str) -> bool:
    """Has this council's lookup shown a moved day to anyone else? Ealing lists one date per bin, so
    a new home's calendar can't show it by itself, but another home's Tuesday bin that turned up
    on Thu 31 Dec does. Only what the council itself sent counts (snapshots), not our corrections."""
    seen: dict[tuple, set[date]] = defaultdict(set)
    for s in db.scalars(select(Snapshot).where(
            Snapshot.council_id == council_id, Snapshot.ok.is_(True), Snapshot.source.in_(("council", "prefetch")),
            Snapshot.fetched_at >= datetime(2026, 11, 20, tzinfo=timezone.utc))
            .order_by(Snapshot.fetched_at.desc()).limit(400)):
        for b in (s.raw or {}).get("bins", []):
            seen[s.round_key, b["type"]].add(date.fromisoformat(b["collectionDate"]))
    for ds in seen.values():
        before = sorted(d for d in ds if d < date(2026, 12, 24))[-2:]
        if len(before) == 2 and (before[1] - before[0]).days % 7 == 0 and any(
                (d - before[1]).days % 7 for d in ds if date(2026, 12, 24) <= d <= date(2027, 1, 9)):
            return True
    return False


def confident(days: dict[date, list[dict]], council, why: list[str], db: Session | None = None) -> bool:
    """Adnan's rule (22 Dec): he only gets something to tick when the dates are confirmed. Two doubts
    are allowed: not having seen this council's changes before, when this calendar or the council's
    notice settles it, and a council that only publishes the next date or two (is_partial): the
    dates it gives are right, and the list says "so far"."""
    if council is None or any(_UNSEEN not in w and not is_partial([w]) for w in why):
        return False
    gss = council.gss_code
    if gss in NOTICES:
        return fits_notice(days, NOTICES[gss])
    return (gss in CHECKED or gss in SHOWS_CHRISTMAS or shows_a_move(days)
            or db is not None and council_shows_moves(db, council.id))


_UNSEEN = "may not include its Christmas changes"


def is_partial(why: list[str]) -> bool:
    """The council hasn't published every date up to LAST_DAY, so the list is only what's out so far."""
    return any("so later ones may be missing" in w for w in why)


def _closed(council) -> tuple[date, ...]:
    """Days nobody's bins are collected. A calendar that shows one hasn't caught up with Christmas.
    Westminster really does collect on New Year's Day."""
    return (XMAS_DAY,) if council is not None and council.gss_code == "E09000033" else (XMAS_DAY, NEW_YEAR)


# ---- does it agree with the council's own page? ------------------------------------------------

def shows_its_moves(db: Session, council) -> bool:
    """This council's lookup is known to have its Christmas changes in it."""
    return council.gss_code in SHOWS_CHRISTMAS or council.gss_code in CHECKED or council_shows_moves(db, council.id)


def vouched(days: dict[date, list[dict]], v: xmas_check.Verdict) -> dict[date, list[dict]]:
    """Only the days with every bin in them. Where a council gives just each bin's next date, a later day
    can be short of one that goes out every week, and the street would leave it in."""
    return {d: b for d, b in days.items() if d <= v.until}


def agrees(db: Session, council, round_key: str | None, today: date, user: User | None = None,
           read: dict | None = None) -> xmas_check.Verdict:
    """Can this list go out with nobody looking? Only when the council's calendar for the home and
    the council's own Christmas page, two readings that know nothing of each other, agree on every
    date (Adnan's rule, 22 Dec 2026)."""
    if council is None:
        return xmas_check.Verdict(xmas_check.UNREAD)
    read = jobs.read_pages(db) if read is None else read
    bins = xmas_check.bins_of(db, user) if user is not None else xmas_check.bins_on(db, round_key)
    v = xmas_check.check(bins, council.gss_code, today, read, shows_its_moves(db, council))
    if v.sure and not any(today < d <= v.until for b in bins for d in b.dates):
        return xmas_check.Verdict(xmas_check.UNSURE, [
            f"Not every bin has its next date out yet: from {_day(v.until + timedelta(days=1))} a day could be short of one."])
    if v.sure:
        ours = xmas_check.not_the_councils(db, round_key, today, user)
        if ours:
            return xmas_check.Verdict(xmas_check.UNSURE, [ours])
        if not holidays.pages(council.gss_code, read)[0].official:
            return xmas_check.Verdict(xmas_check.UNSURE, ["We've only read somebody's copy of its Christmas page, not its own."])
    return v


def _awake(now: datetime) -> bool:
    """Someone who has just signed up is up. Anyone else hears from us between 8 and half past 9."""
    t = now.astimezone(ZoneInfo("Europe/London"))
    return (8, 0) <= (t.hour, t.minute) < (21, 30)


def _last_chance(user: User, now: datetime) -> bool:
    """WhatsApp delivers for a day after they last wrote. Is this about the last time we could?"""
    from app.services import inbox

    last = inbox._aware(user.last_inbound_at)
    if last is None:
        return True
    ends, later = last + inbox.WINDOW - GIVE_UP, now + timedelta(minutes=15)
    morning = (now.astimezone(ZoneInfo("Europe/London")) + timedelta(hours=11)).replace(hour=8, minute=15)
    return ends <= later or not _awake(later) and ends <= morning


def release(db: Session, now: datetime | None = None) -> dict:
    """Every few minutes: whatever is held and now agrees with its council's page goes out, and what
    doesn't is on the board as a job. If it never does, the family question goes without it."""
    from app.services import inbox
    from app.services.reminders import _send_all

    now, today, read = now or datetime.now(timezone.utc), _today(), jobs.read_pages(db)
    stats, unread, stuck = {"sent": 0, "held": 0, "gave_up": 0}, {}, {}

    def waiting_for(council, v, person: str) -> None:
        found, key, title = (unread, "page", "nobody has read its Christmas page") if v.state == xmas_check.UNREAD else \
            (stuck, "list", "a Christmas list is waiting for its dates")
        job = found.setdefault(f"{key}:{council.gss_code}", {"title": f"{council.name}: {title}", "lines": [], "who": [],
                                                            "needs": "claude"})
        if v.state != xmas_check.UNREAD:
            job["lines"] = list(dict.fromkeys([*job["lines"], *v.why]))[:6]
        job["who"].append(person)

    for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == GOT, ChangeLog.detected_at >= now - timedelta(hours=25))).all():
        if (row.diff or {}).get("list") != "held":
            continue
        user = db.get(User, row.scope_id)
        if user is None or not user.phone_e164 or user.status != UserStatus.active or user.property is None:
            row.diff = {**row.diff, "list": "none"}
            db.commit()
            continue
        prop = user.property
        v = agrees(db, prop.council, prop.round_key, today, user, read)
        since = now - inbox._aware(row.detected_at)
        up = (_awake(now) or since < timedelta(minutes=30)) and not inbox.talking(db, user, now)
        fits = get_settings().street_lists and not unasked.why_not(db, user.phone_e164, LIST_KIND, 2, now)
        if fits and v.sure and up and since >= STREET_AFTER and in_window(own_days(db, user), today):
            row.diff = {**{k: x for k, x in row.diff.items() if k == "looked"}, "list": "sent", "how": "page"}
            user.share_nudged_at = now  # their one thing to pass on
            db.commit()  # before sending, so nothing can go twice
            _send_all(db, user.phone_e164, [(LIST_KIND, m) for m in _messages(db, user, today, v)])
            _drafts_done(db, user, "Binjamin")  # a card still waiting for a tick has nothing left to send
            if inbox.enabled():
                offer_family(db, user)
            stats["sent"] += 1
        elif (_last_chance(user, now) or not fits) and up:
            row.diff = {**row.diff, "list": "none"}
            db.commit()
            if inbox.enabled():
                offer_family(db, user)
            stats["gave_up"] += 1
        else:
            if not v.sure:
                waiting_for(prop.council, v, jobs.who(user))
            stats["held"] += 1
        db.commit()
    for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == FAMILY_HELD, ChangeLog.detected_at >= now - timedelta(hours=25))).all():
        d, user = row.diff, db.get(User, row.scope_id)
        if d.get("done") or user is None:
            continue
        if _by_hand(db, user, d["road"], row.detected_at):
            row.diff = {**d, "done": "by hand"}
            db.commit()
            continue
        council = db.scalar(select(Council).where(Council.gss_code == d["gss"]))
        v = agrees(db, council, d["round_key"], today, read=read)
        msgs = [FAMILY_INTRO, list_text(d["road"], vouched(round_days(db, d["round_key"], today), v), user, today,
                                        partial=v.state == xmas_check.SO_FAR)]
        if v.sure and _awake(now) and _send_now(db, user, d["where"], council.name, msgs):
            row.diff = {**d, "done": "sent"}
            jobs.family_sent(db, _thread(db, user), d["where"].split(", ")[-1])
            stats["sent"] += 1
        elif not v.sure and _awake(now) and now - inbox._aware(row.detected_at) > ASK_ADNAN:
            _post_draft(db, user, "family", d["where"], council.name, msgs, v.why,
                        wrong=_wrong(round_days(db, d["round_key"], today), council, today), unsure=True)
            row.diff = {**d, "done": "asked"}
        elif not v.sure:
            waiting_for(council, v, f"{jobs.who(user)} (a relative's road)")
        db.commit()
    jobs.sync(db, "page", unread)
    jobs.sync(db, "list", stuck)
    return stats


def second_look(db: Session, now: datetime | None = None) -> int:
    """After a deploy: whoever joined in the last day and got no list, because we couldn't check it
    then or it was waiting for a tick, is held like anyone else, so a page or a fix that came with
    the deploy reaches them too."""
    now, again = now or datetime.now(timezone.utc), 0
    if not get_settings().lists_by_page or not get_settings().street_lists:
        return 0
    for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == GOT, ChangeLog.detected_at >= now - timedelta(hours=23))).all():
        user = db.get(User, row.scope_id)
        if (row.diff or {}).get("list") not in ("none", "waiting") or row.diff.get("due") or row.diff.get("looked") or user is None \
                or user.property is None or db.scalar(select(Outbox.id).where(
                    Outbox.to_phone == user.phone_e164, Outbox.kind == LIST_KIND).limit(1)):
            continue
        if xmas_check.not_the_councils(db, user.property.round_key, _today(), user):
            continue  # they typed their own days: nothing to check them against
        row.diff = {**row.diff, "list": "held", "looked": now.isoformat()}
        again += 1
    db.commit()
    return again


def _messages(db: Session, user: User, today: date, v: xmas_check.Verdict) -> list[str]:
    days, name = vouched(own_days(db, user), v), road(user.property.address_line)
    so_far = v.state == xmas_check.SO_FAR
    return [street_intro(name, today, late=True, so_far=days if so_far else None),
            list_text(name, days, user, today, partial=so_far)]


def today_line(db: Session, now: datetime) -> str:
    """For the board: how many joined, and how many lists went without anyone."""
    rows = [r.diff or {} for r in db.scalars(select(ChangeLog).where(
        ChangeLog.kind == GOT, ChangeLog.detected_at > now - timedelta(hours=24)))]
    if not rows:
        return ""
    alone = sum(1 for d in rows if d.get("list") == "sent" and d.get("how") == "page")
    ticked, held = sum(1 for d in rows if d.get("list") == "sent") - alone, sum(1 for d in rows if d.get("list") in ("held", "waiting"))
    return (f"_{len(rows)} joined in the last 24 hours. Street lists: {alone} went by themselves"
            + (f", {ticked} needed someone" if ticked else "") + (f", {held} waiting" if held else "") + "._")


# ---- in the welcome ----------------------------------------------------------------------------

def row_for(db: Session, user: User) -> ChangeLog | None:
    return db.scalar(select(ChangeLog).where(ChangeLog.kind == GOT, ChangeLog.scope == "user",
                                             ChangeLog.scope_id == user.id))


def end_welcome(db: Session, user: User, phone: str) -> None:
    """Line up what follows the welcome. Never at the welcome's expense: if anything here fails,
    they've still had the rest and their reminders are on."""
    try:
        with db.begin_nested():
            waiting = line_up(db, user)
        if waiting:
            _in_background(_street_draft, user.id)
    except Exception:
        log.exception("Christmas list failed")


def offer_family(db: Session, user: User) -> None:
    """The family question, once, after a list that waited for a person."""
    from app.services.reminders import _send_all

    if not get_settings().family_question or _today() > TO or db.scalar(select(Outbox.id).where(Outbox.to_phone == user.phone_e164,
                                                          Outbox.kind == FAMILY_KIND).limit(1)):
        return
    _send_all(db, user.phone_e164, [(FAMILY_KIND, family_line(_today()))])


def corrected(db: Session, user: User, text: str) -> None:
    """Someone put a waiting street list right by hand and ticked that: the draft is done with, and
    the family question follows. Any other reply to the resident changes nothing."""
    got = row_for(db, user)
    if got is None or (got.diff or {}).get("list") != "waiting" or not _LIST_RE.search(re.sub(r"[*_~]", "", text or "")):  # Slack's bold or italics
        return
    got.diff = {**got.diff, "list": "sent"}
    user.share_nudged_at = datetime.now(timezone.utc)
    _drafts_done(db, user, "corrected")
    db.commit()
    offer_family(db, user)
    db.commit()


def _by_hand(db: Session, user: User, road_name: str | None, since: datetime) -> bool:
    """Has somebody already answered with this road's list, written in the thread and ticked? Then it
    mustn't go again when the page catches up."""
    said = db.scalars(select(Outbox.body).where(Outbox.to_phone == user.phone_e164, Outbox.kind == "team_reply",
                                                Outbox.error.is_(None), Outbox.created_at > since))
    return any(_LIST_RE.search(re.sub(r"[*_~]", "", t or "")) and (road_name or "").lower() in t.lower() for t in said)


def _drafts_done(db: Session, user: User, by: str) -> None:
    for row in db.scalars(select(ChangeLog).where(ChangeLog.kind == DRAFT, ChangeLog.scope_id == user.id)):
        if row.diff.get("what") == "street" and not row.diff.get("sent_by"):
            row.diff = {**row.diff, "sent_by": by}


_LIST_RE = re.compile(r"\bbins (over (christmas|the holidays|new year)|on christmas eve)\b|^\W*next bins\b", re.I)


def _waiting_today(db: Session) -> int:
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    rows = db.scalars(select(ChangeLog).where(ChangeLog.kind == GOT, ChangeLog.detected_at >= since))
    return sum(1 for r in rows if (r.diff or {}).get("list") == "waiting")


def line_up(db: Session, user: User) -> bool:
    """Queue the street list and the family question (send_due sends them), or hold the list until
    its dates agree with the council's page (release). True when it needs a person's ✅ first
    (LISTS_BY_PAGE off). Nothing the rest of the year, or when we don't have their bins yet."""
    today, s = _today(), get_settings()
    if not FROM <= today <= TO or not user.bin_settings or user.property is None or not (s.street_lists or s.family_question):
        return False
    if row_for(db, user) is not None:
        return False  # they've had theirs: signing up again doesn't bring another
    from app.services import inbox

    days, council = own_days(db, user), user.property.council
    name = road(user.property.address_line)
    why = problems(db, days, council, user.property.round_key, today, user)
    diff: dict = {"list": "none", "due": True, "queue": []}
    if not s.street_lists:
        pass  # just the family question
    elif s.lists_by_page and in_window(days, today):
        v = agrees(db, council, user.property.round_key, today, user)
        if v.sure:
            diff = {"list": "sent", "how": "page", "due": True, "queue": _messages(db, user, today, v)}
        elif not xmas_check.not_the_councils(db, user.property.round_key, today, user):
            diff = {"list": "held", "why": v.why[:3]}  # release() sends it once they agree
    elif not why:
        diff = {"list": "sent", "due": True, "queue": [street_intro(name, today, late=True),
                                                       list_text(name, days, user, today)]}
    elif in_window(days, today) and inbox.enabled() and confident(days, council, why, db) \
            and _waiting_today(db) < STREET_DRAFTS_A_DAY:
        diff = {"list": "waiting"}
    if diff["list"] == "sent":
        user.share_nudged_at = datetime.now(timezone.utc)  # their one thing to pass on
    db.add(ChangeLog(scope="user", scope_id=user.id, kind=GOT, diff=diff))
    analytics.track(user, "xmas_list_offered", list=diff["list"])
    return diff["list"] == "waiting"


def _due_at(row: ChangeLog) -> datetime:
    at = row.detected_at
    return (at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at) + STREET_AFTER


def send_due(db: Session, now: datetime | None = None) -> int:
    """Every minute: the street list, then the family question, to whoever signed up 5 minutes ago."""
    from app.services import inbox
    from app.services.reminders import _send_all

    now, sent = now or datetime.now(timezone.utc), 0
    rows = db.scalars(select(ChangeLog).where(ChangeLog.kind == GOT,
                                              ChangeLog.detected_at >= now - timedelta(hours=23))).all()
    for row in rows:
        if not (row.diff or {}).get("due") or _due_at(row) > now:
            continue
        user = db.get(User, row.scope_id)
        if user is not None and user.phone_e164 and inbox.talking(db, user, now):
            continue  # it goes once they've had their answer
        queue = row.diff.get("queue") or []
        row.diff = {k: v for k, v in row.diff.items() if k not in ("due", "queue")}
        db.commit()  # before sending, so nothing can go twice
        if user is None or not user.phone_e164 or user.status != UserStatus.active:
            continue  # deleted, or said STOP in the meantime
        try:
            if queue and (not get_settings().street_lists or
                          _send_all(db, user.phone_e164, [(LIST_KIND, m) for m in queue])):
                row.diff = {**row.diff, "list": "none"}  # it didn't go
            if inbox.enabled():  # a postcode needs someone there to answer it
                offer_family(db, user)
            db.commit()
            sent += 1
        except Exception:
            log.exception("Christmas list failed")
            db.rollback()
    return sent


def preview(db: Session, user: User) -> list[tuple[str, str]]:
    """XMAS PREVIEW LIST, team numbers only: the same messages for their own home, checked or not."""
    today, days = _today(), own_days(db, user)
    name = road(user.property.address_line if user.property else None)
    out = [(LIST_KIND, street_intro(name, today)), (LIST_KIND, list_text(name, days, user, today))]
    return (out if in_window(days, today) else []) + [(FAMILY_KIND, family_line(today))]


# ---- "what are the days during Christmas?" ---------------------------------------------------

_HOLIDAY_RE = re.compile(r"\b(christmas|xmas|x-mas|new year'?s?|boxing day|bank holidays?|festive|(over|during) the holidays)\b", re.I)
# "Merry Christmas!", "You too, have a lovely Christmas": a wish, not a question
_WISH_RE = re.compile(r"\b(merry|happy|lovely|great|good|enjoy|wonderful|fab|fabulous|nice|brilliant|peaceful|best wishes)\b"
                      r".{0,30}\b(christmas|xmas|new year|boxing day)\b", re.I)
_SAME_TO_YOU_RE = re.compile(r"((thanks|thank you|cheers|aw+|ah+)\W+)?(and )?(you too|same to you|to you too|and you|"
                             r"and to you|likewise)( (too|as well|binjamin|mate))?", re.I)
# Christmas is mentioned, but dates aren't the answer: a tree, wrapping paper, a missed bin, going
# away, a change to their settings. Those go on to the usual replies and the team.
_NOT_DATES_RE = re.compile(r"\b(trees?|wrapping|cards?|recycl(e|able|ed)|decorations?|lights|tip|bulky|boxes|missed|"
                           r"wasn'?t|weren'?t|didn'?t|not (been )?(collected|emptied)|wrong|change|turn|switch|stop|pause|"
                           r"delete|away|abroad|remind me|address|moved house|moving)\b", re.I)


def upcoming(db: Session, user: User) -> dict[date, list[dict]]:
    """Their collections that are still to come, up to LAST_DAY (today's counts until 7am)."""
    from app.services.reminders import _upcoming

    return {d: b for d, b in _upcoming(db, user) if d <= LAST_DAY}


def about_christmas(text: str) -> bool:
    """Over Christmas these messages get a proper answer (holiday_reply), so the all-year "I'll
    message you the new day" line stays out of it."""
    return FROM <= _today() <= LAST_DAY and bool(_HOLIDAY_RE.search(text or ""))


def holiday_reply(db: Session, user: User, text: str):
    """Someone mentions Christmas: a wish gets one back, and a question gets their actual days.
    None for anything else. When a date we hold looks wrong, we say so and the team answers."""
    from app.services.reminders import Reply, _clock, _join, _when

    today = _today()
    if not FROM <= today <= LAST_DAY:
        return None
    t = " ".join((text or "").replace("\u2019", "'").split())
    bare = " ".join(re.sub(r"[^\w\s']+", " ", t).split())
    if _NOT_DATES_RE.search(t):
        return None
    asks = "?" in t or re.search(r"\b(when|what|what's|whats|which|how)\b", t, re.I)
    if (_WISH_RE.search(t) and not asks) or _SAME_TO_YOU_RE.fullmatch(bare):
        new_year = today >= NEW_YEAR or (re.search(r"new year", t, re.I) and not re.search(r"christmas|xmas", t, re.I))
        return Reply("Happy new year! \U0001F389" if new_year else "Merry Christmas! \U0001F384")
    if not _HOLIDAY_RE.search(t):
        return None
    council = user.property.council if user.property else None
    days = upcoming(db, user)
    if council is not None:
        days = vouched(days, xmas_check.check_user(db, user, today, jobs.read_pages(db), shows_its_moves(db, council)))
    name = council.name if council else "your council"
    if not days or set(_closed(council)) & set(days):
        return Reply(f"Let me double-check your Christmas days with {name}. I'll message you here.", team="xmas_ask")
    word = "Christmas" if today <= XMAS_DAY else "holiday"
    moved = dict(db.execute(select(CollectionEvent.date, CollectionEvent.moved_from).where(
        CollectionEvent.round_key == user.property.round_key, CollectionEvent.moved_from.in_((XMAS_DAY, NEW_YEAR)))).all())
    instead = {XMAS_DAY: " (instead of Christmas Day)", NEW_YEAR: " (instead of New Year's Day)"}
    said = {d: _join([bin_tag(b) for b in bins]) for d, bins in days.items()}
    same = len(set(said.values())) == 1 and len(said) > 1
    lines = [f"{_day(d)}{instead.get(moved.get(d), '')}" + ("" if same else f": {bins}") for d, bins in said.items()]
    out = [f"Here are your {word} bin days \U0001F384", "\n".join(lines)]
    end = f"{next(iter(said.values()))} each time." if same else ""
    if user.status == UserStatus.active:
        nudge = f"at {_clock(user.reminder_time)} {_when(user)}"
        if _partial(db, user):
            end += f" {name} only publishes a date or two at a time, so I'll nudge you {nudge} for any later ones too."
        else:
            end += f" I'll nudge you {nudge} each one." if len(said) > 1 else f" I'll nudge you {nudge}."
    if end:
        out.append(end.strip())
    sure = council is not None and council.gss_code in SHOWS_CHRISTMAS
    return Reply("\n\n".join(out), team="" if sure else "xmas_answered")


def _partial(db: Session, user: User) -> bool:
    """A bin whose published dates may run out before LAST_DAY, so the list may be short."""
    by_bin: dict[str, list[date]] = defaultdict(list)
    for d, bins in sorted(own_days(db, user).items()):
        for b in bins:
            by_bin[b["label"]].append(d)
    return any(len(ds) < 2 or ds[-1] + min(b - a for a, b in zip(ds, ds[1:])) <= LAST_DAY for ds in by_bin.values())


# ---- a family postcode -------------------------------------------------------------------------

# A whole postcode anywhere in the message. The last two letters are never C I K M O V, so
# "w10 4pm" isn't one.
_PC_RE = re.compile(r"\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[ABD-HJLNP-UW-Z]{2})\b", re.I)
_THEIRS_RE = re.compile(r"\b(mov(e|ed|ing)|new (address|home|house|flat|place)|my (new )?(address|postcode))\b", re.I)
_YES_RE = re.compile(r"((yes|yeah|yep|yup|sure|go on)( please| then)?|please do|"
                     r"(that would|that'd|would) be (great|lovely|good))", re.I)


def _offered(db: Session, user: User) -> bool:
    if _today() > ANSWER_UNTIL:
        return False
    team = {p.strip() for p in get_settings().xmas_preview_phones.split(",") if p.strip()}
    return user.phone_e164 in team or row_for(db, user) is not None


def handle(db: Session, user: User, phone: str, text: str) -> str | None:
    """Their answer to the family line: a postcode, or a yes. None when it's anything else (their
    own postcode, or a house move, which is a different question)."""
    from app.services import inbox

    t = re.sub(r"[\s.!]+$", "", (text or "").strip())
    found = list(dict.fromkeys(" ".join(m.upper().split()) for m in _PC_RE.findall(t)))
    if not (found or _YES_RE.fullmatch(t)) or not inbox.enabled() or not _offered(db, user):
        return None
    if not found:
        last = db.scalar(select(Outbox).where(Outbox.to_phone == phone).order_by(Outbox.created_at.desc()))
        if last is None or last.kind != FAMILY_KIND:
            return None  # yes to something else
        send_reply(db, phone, ASK_POSTCODE, kind="reply")
        db.commit()
        return ASK_POSTCODE
    own = (user.property.postcode if user.property else "") or ""
    wanted = [pc for pc in map(geo.normalise_postcode, found) if pc != own]
    if not wanted or _THEIRS_RE.search(t):
        return None
    good = []
    for pc in wanted[:3]:
        try:
            geo.lookup_postcode(pc)
        except geo.BadPostcode:
            continue
        except Exception:  # the postcode service is down: a person can still look it up
            log.warning("family postcode lookup failed", exc_info=True)
        good.append(pc)
    if not good:
        send_reply(db, phone, BAD_POSTCODE, kind="reply")
        db.commit()
        return BAD_POSTCODE
    send_reply(db, phone, ON_IT, kind="reply")
    db.commit()
    analytics.track(user, "family_postcode_sent", postcodes=len(good))
    _in_background(_family_drafts, user.id, text, good)
    return ON_IT


# ---- drafts in Slack ---------------------------------------------------------------------------

def _in_background(fn, *args) -> None:
    if get_settings().demo_mode:
        fn(*args)
    else:
        threading.Thread(target=fn, args=args, daemon=True).start()


def _street_draft(user_id: str) -> None:
    """Their road's list, for someone to check. The welcome has already gone out without it."""
    from app.services import inbox

    if not get_settings().demo_mode:
        import time

        time.sleep(10)  # after the welcome is saved
    db = session_factory()()
    try:
        user = db.get(User, user_id)
        if user is None or not user.phone_e164:
            return
        today, prop = _today(), user.property
        days, name = own_days(db, user), road(prop.address_line)
        inbox._post(user.phone_e164, "Just signed up. Their road's Christmas list is ready to tick.", "xmas_list")
        partial = is_partial(problems(db, days, prop.council, prop.round_key, today, user))
        _post_draft(db, user, "street", f"{name or 'their road'}, {_district(prop.postcode)}", prop.council.name,
                    [street_intro(name, today, late=True, so_far=days if partial else None),
                     list_text(name, days, user, today, partial=partial)], [],
                    wrong=_wrong(days, prop.council, today), partial=partial)
        if not db.scalar(select(ChangeLog.id).where(ChangeLog.kind == DRAFT, ChangeLog.scope_id == user.id).limit(1)):
            offer_family(db, user)  # Slack didn't take it, so there's no tick to wait for
            db.commit()
    except Exception:
        log.exception("street list draft failed")
        db.rollback()
    finally:
        db.close()


def _family_drafts(user_id: str, text: str, postcodes: list[str]) -> None:
    """Post what they asked for, then a ready-to-send list for each postcode, looked up from the
    council there and then."""
    from app.services import inbox

    db = session_factory()()
    try:
        user = db.get(User, user_id)
        if user is None or not user.phone_e164:
            return
        inbox._post(user.phone_e164, text, "family")
        waiting = []
        for pc in postcodes:
            if allow("family-list", user_id, 5, 86400):
                if not _family_draft(db, user, pc):
                    waiting.append(_district(pc))
            else:
                waiting.append(_district(pc))
                _post_failed(db, user, pc, "", "They've sent more than five today, so I stopped looking them up.")
        thread = _thread(db, user)
        if waiting and thread is not None:  # they were told "Give me a little while": somebody's waiting
            jobs.asked(db, thread, f"{datetime.now(timezone.utc).timestamp():.6f}", family=waiting)
    except Exception:
        log.exception("family list draft failed")
        db.rollback()
    finally:
        db.close()


def _whose_fault(council, error: str) -> str:
    """Only blames the council for what's the council's."""
    from app.adapters.base import unreachable

    if jobs.supplier_down(council, error):
        return "Its online forms are down, with every council's that uses the same supplier."
    if unreachable(error):
        return "Its site isn't answering us."
    if jobs.plain(error) == jobs.NOT_FOUND:
        return "Its calendar has nothing for the address we asked about."
    return "We can't read its calendar. That's ours to mend, not the council's, and it's on the board."


def _family_draft(db: Session, user: User, pc: str) -> bool:
    """False when they're still waiting for it: it hasn't gone, and there's nothing to tick."""
    from app.adapters.registry import BLOCKED
    from app.models import CouncilStatus
    from app.services.prefetch import SOURCE as PREFETCH
    from app.services.schedule import refresh_round, resolve_property, round_has_calendar

    today, council = _today(), ""
    try:
        council = geo.lookup_postcode(pc).district
        hits = [a for a in geo.lookup_addresses(pc, asker=user.phone_e164 or user.id) if a.uprn or a.house_number]
        if not hits:
            _post_failed(db, user, pc, council, "There's no address list for that postcode.")
            return False
        prop = resolve_property(db, pc, hits[0].uprn, hits[0].house_number, hits[0].line)
        db.commit()
        council = prop.council.name
        if not round_has_calendar(db, prop.round_key):
            if prop.council.status == CouncilStatus.unsupported or prop.council.gss_code in BLOCKED:
                _post_failed(db, user, pc, council, "That council can't be looked up automatically.")
                return False
            res = refresh_round(db, prop, source=PREFETCH)  # nobody lives there yet: not re-checked weekly
            db.commit()
            if res.error:
                jobs.lookup_failed(db, prop.council, _district(pc), res.error)
                _post_failed(db, user, pc, council, _whose_fault(prop.council, res.error))
                return False
        days = round_days(db, prop.round_key, today)
        if not in_window(days, today):
            _post_failed(db, user, pc, council, "Its calendar has no dates for the next two weeks.")
            return False
        roads = {r for r in (road(a.line) for a in hits) if r}
        name = roads.pop() if len(roads) == 1 else road(hits[0].line)
        where = f"{name or 'the road'}, {_district(pc)}"
        if get_settings().lists_by_page:
            v = agrees(db, prop.council, prop.round_key, today)
            msgs = [FAMILY_INTRO, list_text(name, vouched(days, v), user, today, partial=v.state == xmas_check.SO_FAR)]
            if not v.sure or not _send_now(db, user, where, council, msgs):
                db.add(ChangeLog(scope="user", scope_id=user.id, kind=FAMILY_HELD, diff={
                    "gss": prop.council.gss_code, "round_key": prop.round_key, "road": name, "where": where}))
                db.commit()
                return False
            return True
        why = problems(db, days, prop.council, prop.round_key, today)
        msgs = [FAMILY_INTRO, list_text(name, days, user, today, partial=is_partial(why))]
        if not why and _send_now(db, user, where, council, msgs):
            return True
        sure = confident(days, prop.council, why, db)
        _post_draft(db, user, "family", where, council, msgs, [] if sure else why,
                    wrong=_wrong(days, prop.council, today), unsure=not sure, partial=is_partial(why))
        return sure
    except Exception:
        log.exception("family list lookup failed")
        db.rollback()
        _post_failed(db, user, pc, council, "The lookup went wrong.")
        return False


def _send_now(db: Session, user: User, where: str, council: str, messages: list[str]) -> bool:
    """Every date checks out, so it goes straight away and the thread keeps a copy. False when
    WhatsApp wouldn't take it: then it's put in Slack like any other."""
    from app.services import inbox
    from app.services.reminders import _send_all

    if _send_all(db, user.phone_e164, [(LIST_KIND, m) for m in messages], asked=True):  # they sent us the postcode
        db.commit()
        return False
    db.add(ChangeLog(scope="user", scope_id=user.id, kind=DRAFT,
                     diff={"what": "family", "messages": messages, "sent_by": "Binjamin"}))
    db.commit()
    thread = _thread(db, user)
    if thread is not None:
        quoted = "\n".join(f"> {line}" for m in messages for line in m.splitlines())
        inbox._say(thread.channel, thread.thread_ts, f"Sent the bins for {where} · {council} "
                   f":white_check_mark: (every date passed the checks)\n{quoted}")
    return True


def _district(postcode: str | None) -> str:
    return (postcode or "").split(" ")[0]


def _thread(db: Session, user: User) -> InboxThread | None:
    return db.scalar(select(InboxThread).where(InboxThread.phone_e164 == user.phone_e164)
                     .order_by(InboxThread.last_at.desc()))


def _council_link(council: str) -> str:
    q = quote_plus(f"{council} council Christmas bin collections 2026")
    return f"<https://www.google.com/search?q={q}|{council}'s Christmas bin dates>"


def _wrong(days: dict[date, list[dict]], council, today: date) -> str:
    """'Fri 25 Dec and Fri 1 Jan' when the list has a day nobody collects on."""
    from app.services.reminders import _join

    shown = in_window(days, today)
    days_off = [_day(d) for d in _closed(council) if d in shown]
    return _join(days_off) if days_off else ""


def _post_draft(db: Session, user: User, what: str, where: str, council: str, messages: list[str],
                why: list[str], wrong: str = "", unsure: bool = False, partial: bool = False) -> None:
    """The exact messages, in the resident's thread. A ✅ on this post sends them (approve), unless
    a date in them is wrong or not confirmed: then it takes a corrected reply."""
    from app.services import inbox

    thread = _thread(db, user)
    if thread is None:
        return
    title = "Needs correcting" if wrong else "Not confirmed" if unsure else "Ready to send"
    lines = [f"*{title}: bins for {where} · {council}* {get_settings().slack_alert_mention}".rstrip()]
    if why:
        lines += [f"Check it against {_council_link(council)} first:"] + [f"• {w}" for w in why]
    elif partial:
        lines.append(f"{council} only publishes the next date or two, so this is what's out so far. "
                     "Look for a weekly bin that's missing from a later day before you tick it.")
    else:
        lines.append(f"Every date comes from {council}'s own calendar, and its Christmas changes are in it.")
    for m in messages:
        lines += [""] + [f"> {line}" for line in m.splitlines()]
    lines += ["", (f":no_entry: Ticking this one won't send it, because nobody collects on {wrong}. Copy the list "
                   "into a reply in this thread, put the dates right and :white_check_mark: that.") if wrong else
              (":no_entry: Ticking this one won't send it: the dates aren't confirmed. Once they are, copy the "
               "list into a reply in this thread and :white_check_mark: that.") if unsure else
              ":white_check_mark: this message to send it as it is. To change something, write the "
              "whole reply in this thread and tick that instead."]
    data = inbox._api("chat.postMessage", channel=thread.channel, thread_ts=thread.thread_ts,
                      text="\n".join(lines), unfurl_links=False, unfurl_media=False)
    if data.get("ok"):
        thread.last_at = datetime.now(timezone.utc)
        db.add(ChangeLog(scope="user", scope_id=user.id, kind=DRAFT, diff={
            "ts": data["ts"], "thread_id": thread.id, "thread_ts": thread.thread_ts, "what": what,
            "messages": messages, "wrong": wrong, "unsure": unsure}))
        db.commit()


def _post_failed(db: Session, user: User, pc: str, council: str, reason: str) -> None:
    from app.services import inbox
    from app.services.reminders import share_link

    thread = _thread(db, user)
    if thread is None:
        return
    where = " · ".join(x for x in (_district(pc), council) if x)
    lines = [f"*No list yet for {where}* {get_settings().slack_alert_mention}".rstrip(), reason,
             (f"Look the dates up on {_council_link(council)}" if council else "Look the dates up")
             + ", write the reply in this thread and :white_check_mark: it.",
             f"The bottom line to use: \U0001F3A9 Courtesy of {get_settings().brand_name}: {share_link(user)}"]
    inbox._api("chat.postMessage", channel=thread.channel, thread_ts=thread.thread_ts,
               text="\n".join(lines), unfurl_links=False, unfurl_media=False)


def approve(db: Session, ts: str, approver: str) -> tuple[str, str] | None:
    """A ✅ on a draft: send exactly what it shows. Returns (thread, what to say there), or None
    when that message isn't a draft."""
    from app.services import inbox
    from app.services.reminders import _send_all

    since = datetime.now(timezone.utc) - timedelta(days=30)
    row = next((r for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == DRAFT,
                                                              ChangeLog.detected_at >= since))
                if (r.diff or {}).get("ts") == ts), None)
    if row is None:
        return None
    d = row.diff
    if d.get("sent_by"):
        return d["thread_ts"], ""  # a second ✅
    if d.get("wrong"):
        return d["thread_ts"], (f"Not sent: nobody collects on {d['wrong']}. Copy the list into a reply here, put "
                                "the dates right and tick that.")
    if d.get("unsure"):
        return d["thread_ts"], ("Not sent: these dates aren't confirmed. Once they are, copy the list into a "
                                "reply here and tick that.")
    user = db.get(User, row.scope_id)
    if user is None or not user.phone_e164:
        return d["thread_ts"], "Not sent: this person deleted their account."
    last_in = inbox._aware(user.last_inbound_at)
    if last_in is None or inbox._now() - last_in > inbox.WINDOW:
        return d["thread_ts"], ("Not sent: it's been more than 24 hours since they last messaged, so "
                                "WhatsApp won't deliver a free reply.")
    family = d.get("what") == "family"  # they sent us the postcode: it's an answer
    why = None if family else unasked.why_not(db, user.phone_e164, LIST_KIND, len(d["messages"]))
    if why:
        return d["thread_ts"], f"Not sent: {why}."
    row.diff = {**d, "sent_by": approver or "?"}
    db.add(InboxReply(thread_id=d["thread_id"], slack_ts=ts, approved_by=approver or "?"))
    got = row_for(db, user) if d.get("what") == "street" else None
    if got is not None and _due_at(got) > datetime.now(timezone.utc):  # ticked in the first 5 minutes
        got.diff = {"list": "sent", "due": True, "queue": d["messages"]}
        user.share_nudged_at = datetime.now(timezone.utc)
        db.commit()
        at = _due_at(got).astimezone(ZoneInfo("Europe/London"))
        return d["thread_ts"], f"Approved by <@{approver}> :white_check_mark: It goes at {at:%H:%M}, 5 minutes after they signed up."
    db.commit()  # before sending, so a second ✅ can't send it twice
    errors = _send_all(db, user.phone_e164, [(LIST_KIND, m) for m in d["messages"]], asked=family)
    if errors:
        db.commit()
        return d["thread_ts"], f"Couldn't send: {errors[0][:200]}"
    if d.get("what") == "street":
        user.share_nudged_at = datetime.now(timezone.utc)
        got = row_for(db, user)
        if got is not None:
            got.diff = {**got.diff, "list": "sent"}
        db.commit()
        offer_family(db, user)
    db.commit()
    return d["thread_ts"], f"Sent on WhatsApp :white_check_mark: (approved by <@{approver}>)"


# ---- the nightly report ------------------------------------------------------------------------

def report_lines(db: Session, end: datetime) -> list[str]:
    """One short section for the daily report, once anyone has had a list."""
    from app.models import Referral

    rows = list(db.scalars(select(ChangeLog).where(ChangeLog.kind == GOT, ChangeLog.detected_at < end)))
    if not rows:
        return []
    ids = {r.scope_id for r in rows}
    state = [r.diff.get("list") for r in rows]
    drafts = [r.diff for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == DRAFT, ChangeLog.detected_at < end))]
    family = [d for d in drafts if d.get("what") == "family"]
    opens = sum(1 for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == "ref_visit",
                                                              ChangeLog.detected_at < end)) if r.scope_id in ids)
    joined = sum(1 for r in db.scalars(select(Referral)) if r.referrer_id in ids)
    waiting = sum(1 for d in drafts if not d.get("sent_by")) + state.count("held")
    alone = sum(1 for r in rows if r.diff.get("list") == "sent" and r.diff.get("how") == "page")
    return ["*🎁 Christmas lists for new sign-ups* _(from Tue 22 Dec)_",
            f"• Signed up: {len(rows)}  ·  got their road's list: *{state.count('sent')}*"
            + (f" ({alone} with nobody looking)" if alone else "") + (f"  ·  waiting: *{waiting}*" if waiting else ""),
            f"• Family lists: {len(family)} looked up, {sum(1 for d in family if d.get('sent_by'))} sent",
            f"• Their links: {opens} opened, *{joined}* joined", ""]
