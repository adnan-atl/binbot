"""
Sign-up steps shared by the website (api/routes.py) and the WhatsApp sign-up (services/wa_signup.py).
Both go through these functions, so any change to how an address becomes a calendar, which bins
get seeded, or what turns reminders on applies to both.
"""
import logging
import secrets
from time import monotonic
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.base import unreachable
from app.adapters.registry import BLOCKED
from app.api import schemas as S
from app.core.config import get_settings
from app.core.db import session_factory
from app.models import (
    BinCategory,
    ChangeLog,
    CollectionEvent,
    CouncilStatus,
    Property,
    User,
    UserBinSetting,
    UserStatus,
)
from app.services import kept_invites
from app.services.normalize import describe_rule, display_label, is_daily
from app.services.reminders import credit_referral, rebuild_reminders
from app.services.schedule import (NO_LOOKUP, bin_week, council_is_quick, exact_home, get_or_create_council, lapsed_bins,
                                   own_bins, refresh_round, resolve_property, round_has_calendar, schedule_for,
                                   resident_dates)
from app.services.verify import rescue_round, verify_round

log = logging.getLogger(__name__)


# A council lookup slower than this (or failing) pings the team in Slack: someone was left
# watching the spinner.
SLOW_LOOKUP_SECONDS = 20


@dataclass
class StartResult:
    user: User
    prop: Property
    source: str  # demo | council | neighbours | map | saved | manual
    error: str | None
    shared: bool  # reused a neighbour's calendar: no council lookup happened


def new_referral_code() -> str:
    return secrets.token_urlsafe(6)[:8].lower()


def start_signup(db: Session, postcode: str, uprn: str | None = None,
                 house_number: str | None = None, address_line: str | None = None,
                 referral_code: str | None = None, user: User | None = None) -> StartResult:
    """
    Address in, calendar out: find or create the property, fetch its round from the council
    (or reuse a neighbour's), and seed one bin setting per council bin. Creates the user, or
    attaches the property to `user` (WhatsApp sign-up already has one, holding the number).
    Raises geo.BadPostcode. Commits.
    """
    prop = resolve_property(db, postcode, uprn, house_number, address_line)
    council = prop.council
    if user is None:
        user = User(referral_code=new_referral_code())
        db.add(user)
    user.property_id = prop.id
    user.property = prop
    if referral_code and not user.referred_by_id:
        ref = db.scalar(select(User).where(User.referral_code == referral_code))
        if ref and ref.id != user.id:
            user.referred_by_id = ref.id
    db.flush()

    started = monotonic()
    source, error, shared, on_map = "manual", None, False, False
    if get_settings().demo_mode:
        source = "demo"
    stored = round_has_calendar(db, prop.round_key)
    lapsed = lapsed_bins(db, prop.round_key) if stored else {}
    # A council that blocks automated lookups isn't asked at all: no wait, straight to hand entry.
    can_ask = council.status != CouncilStatus.unsupported and council.gss_code not in BLOCKED
    mine = None
    if stored and not (lapsed and can_ask):
        # A neighbour already fetched this postcode's round: reuse its days. Which bins this
        # home has is its own, so a council that answers quickly is asked about that.
        source, shared = "neighbours", True
        if can_ask and council_is_quick(db, council):
            mine = own_bins(db, prop)
    elif not stored and copy_neighbour_manual(db, user, prop):
        # The council can't be asked (or wasn't answering) and a neighbour typed their days in
        # by hand: same postcode, same lorry, so they're this home's days too.
        source, shared = "neighbours", True
    elif can_ask:
        res = refresh_round(db, prop, source="demo" if source == "demo" else "council",
                            waiting=True)
        if res.error and stored:
            # The stored calendar has a bin with no dates left (the council only publishes the
            # next one) and asking again failed: what we hold still beats nothing.
            source, shared = "neighbours", True
        # A site that isn't answering won't answer for the neighbours either: don't make the
        # resident wait through two more timeouts.
        elif res.error and not unreachable(res.error) and rescue_round(db, prop):
            source = "neighbours"  # this address failed; a neighbour's calendar worked
        elif res.error:
            error = res.error
            if where := without_the_checker(db, user, prop):  # the council's own map, or what we'd saved
                source, on_map = where, True
        else:
            source = source if source == "demo" else "council"
            if lapsed:
                restore_lapsed_bins(db, prop.round_key, lapsed, skip=user.id)
    if not error:
        seed_settings(db, user, prop, only=mine)
    db.commit()
    if not error and not shared:  # neighbours reuse a round that was already checked
        log_checks(db, prop)
    db.commit()
    secs = monotonic() - started
    user.lookup_seconds, user.lookup_source = round(secs, 1), source if on_map or not error else "manual"
    db.commit()
    if source == "council" and not error:
        # A fresh lookup means nobody nearby is set up yet: get the neighbouring postcodes'
        # calendars ready in the background, so the rest of the street loads instantly.
        from app.services import prefetch

        prefetch.start(prop.id)
    missing = council.status == CouncilStatus.unsupported and council.gss_code not in BLOCKED
    if not shared and (error or missing or secs > SLOW_LOOKUP_SECONDS):
        from app.services import inbox  # Slack: we look into it

        inbox.alert_slow_lookup(prop, secs, source, error or (NO_LOOKUP if missing else None))
    if on_map:
        error = None  # nothing the resident has to do about it
    return StartResult(user=user, prop=prop, source=source if not error else "manual",
                       error=error, shared=shared)


def without_the_checker(db: Session, user: User, prop) -> str:
    """The bins the council's own map gives this home, or the council gave us for the street earlier, as days
    of their own: they're shown to the resident to say yes to, and the council's calendar takes over when
    it's back (own_days.adopt). Says where they're from: "map", "saved", or "" when there are none."""
    from app.services import own_days

    found, where = own_days.for_this_home(db, prop)
    for b in found:
        db.add(UserBinSetting(user_id=user.id, label=own_days.KINDS[b.category], category=BinCategory(b.category),
                              override_rule={**b.rule, own_days.STAND_IN: True}))
    db.flush()
    return where if found else ""


def copy_neighbour_manual(db: Session, user: User, prop) -> bool:
    """Give `user` the bins a neighbour on the same round entered by hand. The most recent
    neighbour wins (their days are the freshest). False when nobody has typed any in."""
    rows = db.execute(
        select(UserBinSetting, User.id)
        .join(User, User.id == UserBinSetting.user_id)
        .join(Property, Property.id == User.property_id)
        .where(Property.round_key == prop.round_key, User.id != user.id,
               User.status != UserStatus.stopped,
               UserBinSetting.bin_type_id.is_(None), UserBinSetting.override_rule.is_not(None))
        .order_by(User.created_at.desc())
    ).all()
    if not rows:
        return False
    donor = rows[0][1]
    for s, uid in rows:
        if uid != donor or not s.enabled:
            continue
        db.add(UserBinSetting(user_id=user.id, label=s.label, category=s.category,
                              override_rule=dict(s.override_rule), colour=s.colour))
    db.flush()
    return True


def log_checks(db: Session, prop) -> None:
    """Checker results are for ops, never shown to the resident: log them for review."""
    _, found = schedule_for(db, prop, with_checks=True)
    for c in found:
        db.add(ChangeLog(scope="round", scope_id=prop.round_key,
                         kind="data_conflict" if c["kind"] == "conflict" else "missing_stream",
                         diff=c))


# A council bin starts unticked for new sign-ups once most of that council's residents have
# unticked it (garden waste is a paid extra in most places; some councils list every service
# for every address). The site shows "Which bins do you put out?" so they can tick it back.
UNUSED_MIN_RESIDENTS = 10
UNUSED_SHARE = 0.5


def mostly_unused(db: Session, bin_type_ids: list[str]) -> set[str]:
    """Bin types that more than UNUSED_SHARE of at least UNUSED_MIN_RESIDENTS active residents
    have switched off."""
    if not bin_type_ids:
        return set()
    rows = db.execute(
        select(UserBinSetting.bin_type_id, UserBinSetting.enabled, func.count())
        .join(User, User.id == UserBinSetting.user_id)
        .where(UserBinSetting.bin_type_id.in_(bin_type_ids), User.status == UserStatus.active)
        .group_by(UserBinSetting.bin_type_id, UserBinSetting.enabled)).all()
    on: dict[str, int] = {}
    off: dict[str, int] = {}
    for bt, enabled, n in rows:
        (on if enabled else off)[bt] = n
    return {bt for bt, n in off.items()
            if n + on.get(bt, 0) >= UNUSED_MIN_RESIDENTS and n > UNUSED_SHARE * (n + on.get(bt, 0))}


def seed_settings(db: Session, user: User, prop, only: set | None = None) -> None:
    """One UserBinSetting per council bin on the property's round; with `only`, just the bins
    the council lists for this home (schedule.own_bins)."""
    for s in db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id,
                                                      UserBinSetting.bin_type_id.is_not(None),
                                                      UserBinSetting.override_rule.is_(None))):
        db.delete(s)
    db.flush()
    found = schedule_for(db, prop)
    if only:
        found = [b for b in found if b["bin_type_id"] in only] or found
    unused = mostly_unused(db, [b["bin_type_id"] for b in found])
    for b in found:
        db.add(UserBinSetting(user_id=user.id, bin_type_id=b["bin_type_id"],
                              label=b["label"], category=BinCategory(b["category"]),
                              enabled=b["bin_type_id"] not in unused))
    db.flush()


def restore_lapsed_bins(db: Session, round_key: str, lapsed: dict, skip: str | None = None) -> int:
    """Residents who joined a round while one of its bins had no dates left (schedule.lapsed_bins)
    were never offered that bin. Now the council has been asked again, give it to them. Someone
    who joined while it was still showing and removed it is left alone. Returns bins added."""
    added = 0
    users = db.scalars(select(User).join(Property, Property.id == User.property_id)
                       .where(Property.round_key == round_key)).all()
    for u in users:
        if u.id == skip or u.property is None or u.created_at is None:
            continue
        have = set(db.scalars(select(UserBinSetting.bin_type_id)
                              .where(UserBinSetting.user_id == u.id)).all())
        found = [b for b in schedule_for(db, u.property)
                 if b["bin_type_id"] in lapsed and b["bin_type_id"] not in have
                 and u.created_at.date() > lapsed[b["bin_type_id"]]]
        if not found:
            continue
        unused = mostly_unused(db, [b["bin_type_id"] for b in found])
        for b in found:
            db.add(UserBinSetting(user_id=u.id, bin_type_id=b["bin_type_id"], label=b["label"],
                                  category=BinCategory(b["category"]),
                                  enabled=b["bin_type_id"] not in unused))
            added += 1
        db.flush()
        rebuild_reminders(db, u)
    return added


def add_new_bins(db: Session, round_key: str, dry_run: bool = False) -> list[tuple[str, str]]:
    """Bins the council started listing for a round after a resident joined it: give them to
    that resident, switched on. A Glasgow resident joined when the council's page showed only
    their Blue and Green bins; Brown, Grey and Purple appeared a week later and they never got
    a reminder for them (Dec 2026). A bin they already have a setting for, on or off, is theirs
    to keep as it is, and so is a kind of bin they already have (a renamed bin) and garden waste; a bin the council already listed when they joined was left out on purpose
    (only their own bins) and stays out. Returns (user id, bin label) for each bin added."""
    first_seen = dict(db.execute(
        select(CollectionEvent.bin_type_id, func.min(CollectionEvent.first_seen_at))
        .where(CollectionEvent.round_key == round_key)
        .group_by(CollectionEvent.bin_type_id)).all())
    added: list[tuple[str, str]] = []
    users = db.scalars(select(User).join(Property, Property.id == User.property_id)
                       .where(Property.round_key == round_key)).all()
    for u in users:
        if u.property is None or u.created_at is None or not u.bin_settings or u.wa_step:
            continue
        have = {s.bin_type_id for s in u.bin_settings}
        # A kind of bin they already have under another name is the same bin renamed (Brighton's
        # "Refuse" became "General waste" when its scraper changed): adding it would remind them
        # twice. Garden waste is a paid extra almost everywhere: never switched on unasked.
        kinds = {s.category.value for s in u.bin_settings}
        joined = u.created_at if u.created_at.tzinfo else u.created_at.replace(tzinfo=timezone.utc)
        new = []
        for b in schedule_for(db, u.property):
            seen = first_seen.get(b["bin_type_id"])
            if b["bin_type_id"] in have or seen is None:
                continue
            if b["category"] in kinds or b["category"] == BinCategory.garden.value:
                continue
            seen = seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)
            if seen > joined:
                new.append(b)
        if not new:
            continue
        added += [(u.id, b["label"]) for b in new]
        if dry_run:
            continue
        unused = mostly_unused(db, [b["bin_type_id"] for b in new])
        for b in new:
            db.add(UserBinSetting(user_id=u.id, bin_type_id=b["bin_type_id"], label=b["label"],
                                  category=BinCategory(b["category"]),
                                  enabled=b["bin_type_id"] not in unused))
        db.flush()
        db.refresh(u)
        rebuild_reminders(db, u)
    return added


def fill_gaps(db: Session, user: User) -> None:
    """If the checker found a gap, ask the council about a neighbour or two on the same
    postcode and fill it (re-seeding the bins). Quick enough to wait for."""
    started = monotonic()
    if user.property and verify_round(db, user.property, confirm=False)["filled"]:
        seed_settings(db, user, user.property)
    if user.lookup_seconds is not None:  # the loader waited for this too
        user.lookup_seconds = round(user.lookup_seconds + monotonic() - started, 1)


def confirm_round(property_id: str) -> None:
    """Background: confirm the round with a neighbour (at most once a week per round). Doesn't
    change what the resident sees, so nobody waits for it."""
    db = session_factory()()
    try:
        prop = db.get(Property, property_id)
        if prop is not None:
            verify_round(db, prop)
            db.commit()
    except Exception:  # never surfaces to the resident; ops see it in the logs
        log.exception("confirm_round failed for %s", property_id)
        db.rollback()
    finally:
        db.close()


def activate(db: Session, user: User) -> int:
    """Turn reminders on: schedule them and credit whoever referred this resident. The caller
    sends the welcome. Returns how many reminders are scheduled."""
    user.status = UserStatus.active
    user.start_code = None
    n = rebuild_reminders(db, user)
    kept_invites.give_back(db, user)
    credit_referral(db, user)
    return n


# Councils ask for bins out by about 7am, so after that today's collection has as good as gone:
# from then on "next" means the next one after today.
SAME_DAY_CUTOFF = time(7, 0)


def first_showable_day(now: datetime | None = None) -> date:
    """Today until SAME_DAY_CUTOFF (London time), then tomorrow."""
    now = now or datetime.now(ZoneInfo(get_settings().timezone))
    return now.date() if now.time() < SAME_DAY_CUTOFF else now.date() + timedelta(days=1)


def bins_out(db: Session, user: User, now: datetime | None = None) -> list[S.BinOut]:
    """The resident's bins with their days and next dates, as both sign-ups show them."""
    first = first_showable_day(now).isoformat()
    council_bins = {b["bin_type_id"]: b for b in schedule_for(db, user.property)} if user.property else {}
    out = []
    for s in db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id)):
        colours: list[str] = []
        if s.override_rule:
            dates = resident_dates(db, user.property, s)
            rule = describe_rule(dates)
            rule["days"] = s.override_rule.get("days", rule["days"])
            rule["frequency"] = s.override_rule.get("frequency", rule["frequency"])
            upcoming = [d.isoformat() for d in dates if d.isoformat() >= first][:4]
            colour, manual, options = None, True, []
            rule["anchor"] = s.override_rule.get("anchor")
            rule["moves"] = s.override_rule.get("moves") or {}
        elif s.bin_type_id in council_bins:
            cb = council_bins[s.bin_type_id]
            rule = {"days": cb["days"], "frequency": cb["frequency"], "next": cb["next"],
                    "purpose": cb["purpose"], "frequency_source": cb.get("frequency_source", "")}
            # The round's real dates (bank holiday moves included), as schedule_for has them
            upcoming = [d for d in cb["dates"] if d >= first][:4]
            colour, manual, options = cb["colour"], False, cb.get("colour_options", [])
            colours = cb.get("colours", [])
            rule["anchor"] = bin_week(db, user.property, s.bin_type_id, s.category.value)
        else:
            rule, colour, manual, options = {"days": [], "frequency": "irregular", "next": None}, None, True, []
            upcoming = []
        if upcoming:  # today's collection after the cutoff isn't "next" any more
            rule["next"] = upcoming[0]
        # Council bins get the resident-facing name ("General waste (black bin)"); bins they
        # added or renamed themselves keep their own words
        label = s.label if manual else display_label(s.label, s.category.value)
        out.append(S.BinOut(setting_id=s.id, bin_type_id=s.bin_type_id, label=label,
                            category=s.category.value, colour=s.colour or colour, enabled=s.enabled,
                            colour_options=[] if (s.colour or colour) else options,
                            colours=[] if s.colour else colours,
                            manual=manual, upcoming=upcoming, daily=is_daily(rule["days"]), **rule))
    return out


# ---- council not answering at sign-up: keep the resident, fetch their days later --------------

CHASE_EVERY = timedelta(minutes=20)  # ask a quiet council about a waiting resident this often


def waiting_for_calendar(db: Session, user: User) -> bool:
    """Reminders on, but no bins yet: the council didn't answer when they signed up and they
    left their number for us to send their days later (any council, any reason it failed)."""
    if user.property is None:
        return False
    return not db.scalar(select(UserBinSetting.id).where(UserBinSetting.user_id == user.id).limit(1))


def chat_open(user: User) -> bool:
    """WhatsApp takes our own words for a day after somebody last wrote to us, then only its templates."""
    at = user.last_inbound_at
    if at is None:
        return True  # not recorded: worth a try
    return datetime.now(timezone.utc) - (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) < timedelta(hours=24)


def chase_calendars(db: Session) -> dict:
    """Every few minutes: for each resident still waiting (waiting_for_calendar), ask their
    council again (or take a neighbour's calendar when only their address fails). The moment
    their days arrive: bins seeded, reminders booked, and a message with their first collection."""
    from app.models import Snapshot
    from app.providers.messaging import send_message
    from app.services.reminders import calendar_ready_text

    stats = {"waiting": 0, "asked": 0, "ready": 0}
    cut = datetime.now(ZoneInfo("UTC")) - CHASE_EVERY
    asked: set[str] = set()
    users = db.scalars(select(User).where(User.status == UserStatus.active,
                                          User.phone_e164.is_not(None),
                                          User.property_id.is_not(None))).all()
    for user in users:
        if not waiting_for_calendar(db, user):
            continue
        stats["waiting"] += 1
        prop = user.property
        council = prop.council
        if council and council.status == CouncilStatus.unsupported:  # its lookup may be newer than they are
            council = get_or_create_council(db, council.gss_code, council.name)
        if not round_has_calendar(db, prop.round_key) and prop.round_key not in asked:
            if (not council or council.status == CouncilStatus.unsupported
                    or council.gss_code in BLOCKED):
                continue
            last = db.scalar(select(func.max(Snapshot.fetched_at)).where(
                Snapshot.round_key == prop.round_key, Snapshot.source != "projected"))
            if last is not None and last.tzinfo is None:
                last = last.replace(tzinfo=ZoneInfo("UTC"))
            if last is not None and last > cut:
                continue
            asked.add(prop.round_key)
            stats["asked"] += 1
            try:
                prop = user.property = exact_home(db, prop)
                res = refresh_round(db, prop, source="council")
                if res.error and not unreachable(res.error):
                    rescue_round(db, prop, wide=True)
                db.commit()
            except Exception:  # noqa: BLE001 - one council mustn't stop the others
                db.rollback()
                log.exception("chase_calendars: lookup failed for %s", prop.round_key)
                continue
        if not round_has_calendar(db, prop.round_key):
            continue
        seed_settings(db, user, prop)
        rebuild_reminders(db, user)
        db.flush()
        if chat_open(user):  # after that WhatsApp won't take it, and their first reminder tells them
            send_message(db, user.phone_e164, calendar_ready_text(db, user), kind="calendar_ready")
        db.commit()
        stats["ready"] += 1
        from app.services import inbox

        inbox.announce_days(db, user, "council")
    if stats["ready"]:
        log.info("chase_calendars: %s", stats)
    return stats
