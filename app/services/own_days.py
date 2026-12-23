"""
Bin days from the resident, in the chat, a tap at a time:

  which bin → which day → how often → which week → "Got it"

For somebody whose council isn't answering, so they don't have to wait for it, and for anybody who
wants to add a bin later. On 22 and 23 Dec 2026, 29 people joined while their council was down. The
only way to tell us their days was to go back to the website, and 25 of them were left with no bins.

  on_the_map()  what the council's own map says, where it has one (council_maps.py),
  saved_for()  what the council said about this postcode before it stopped answering (saved_days.py), and
  nearby()  what the council told us for the postcodes round the corner, all to offer as a question
  start()   the first question; tap() and said() take it from there, by tap or in their own words
  adopt()   the council is back and agrees with what they told us: its calendar takes over

Never a guess: neighbours' days are only ever a question, and nothing is booked until they say yes.
Where we were is kept in the tap itself (give:day:general:TUE), so an old menu still works.
"""
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.manual import expand_rule
from app.adapters.registry import BLOCKED
from app.core.config import get_settings
from app.core.errors import POSTCODE
from app.models import (
    BinCategory,
    BinType,
    ChangeLog,
    CollectionEvent,
    Council,
    CouncilStatus,
    Property,
    Snapshot,
    User,
    UserBinSetting,
    UserStatus,
)
from app.services import analytics, council_maps, geo, holidays, quorum, saved_days
from app.services.schedule import (
    BORROWED_SOURCES,
    moved_dates,
    resident_dates,
    round_has_calendar,
    schedule_for,
)

T = "give:"  # every tap here starts with this
STAND_IN = "stand_in"  # on a rule given because the council wasn't answering: adopt() may replace it

KINDS = {"general": "General waste", "recycling": "Recycling", "food": "Food waste", "garden": "Garden waste",
         "glass": "Glass", "paper": "Paper and card"}
DAYS = {"MON": "Monday", "TUE": "Tuesday", "WED": "Wednesday", "THU": "Thursday", "FRI": "Friday",
        "SAT": "Saturday", "SUN": "Sunday"}
OFTEN = {"weekly": ("Every week", 1), "fortnightly": ("Every 2 weeks", 2), "three_weekly": ("Every 3 weeks", 3),
         "four_weekly": ("Every 4 weeks", 4)}

CHRISTMAS = (date(2026, 12, 24), date(2027, 1, 9))  # when a usual day may not be the day


def _today() -> date:
    return datetime.now(ZoneInfo(get_settings().timezone)).date()


def _say(d: date) -> str:
    return d.strftime("%a %-d %b")


def _council(user: User) -> Council | None:
    return user.property.council if user.property else None


def can_wait(council: Council | None) -> bool:
    """Whether its days may still turn up by themselves (signup.chase_calendars asks again)."""
    return council is not None and council.status != CouncilStatus.unsupported and council.gss_code not in BLOCKED


# ---- the postcodes round the corner --------------------------------------------------------------

# Measured on the server, 23 Dec 2026, by hiding each postcode we have the council's calendar for and
# asking the ones around it (everything but garden waste had to match, dates and all). Within 250m, two
# that agree with each other were right 45 times in 46, and the one nearest alone 62 in 67. By 500m to
# 1km it's 13 in 51. All from a few councils, and the lorry can turn at any corner: so it's a question.
NEAR_METRES, NEAR_NEEDED, NEAR_ASKED = 250, 2, 3


@dataclass
class Suggestion:
    category: str
    rule: dict
    next: date


def _metres(a: Property, b: Property) -> float:
    x = math.radians(b.lng - a.lng) * math.cos(math.radians((a.lat + b.lat) / 2))
    return 6_371_000 * math.hypot(x, math.radians(b.lat - a.lat))


def _councils_own(db: Session, round_key: str, today: date) -> dict[str, dict[str, set[date]]]:
    """{kind of bin: {bin: dates}} the council itself gave for a round, a few weeks back included."""
    out: dict[str, dict[str, set[date]]] = {}
    for bt, cat, d in db.execute(
            select(BinType.id, BinType.category, CollectionEvent.date)
            .join(BinType, BinType.id == CollectionEvent.bin_type_id)
            .join(Snapshot, Snapshot.id == CollectionEvent.snapshot_id)
            .where(CollectionEvent.round_key == round_key, CollectionEvent.date >= today - timedelta(days=70),
                   Snapshot.source.not_in((*BORROWED_SOURCES, "manual")))):
        out.setdefault(cat.value, {}).setdefault(bt, set()).add(d)
    return out


def nearby(db: Session, prop: Property | None, today: date | None = None) -> list[Suggestion]:
    """What to ask this home about, from the postcodes around it: only when the nearest ones agree on
    every date, and only bins whose dates we can say exactly the way the council does. Garden waste is
    left out: it's a paid extra, so next door having it says nothing."""
    today = today or _today()
    if prop is None or prop.lat is None or prop.lng is None or not prop.council_id:
        return []
    box = NEAR_METRES / 60_000  # degrees; wide enough for longitude at this latitude
    homes = db.scalars(select(Property).where(
        Property.council_id == prop.council_id, Property.round_key.like("pc:%"),
        Property.round_key != prop.round_key, Property.postcode != prop.postcode,
        Property.lat.between(prop.lat - box, prop.lat + box), Property.lng.between(prop.lng - box, prop.lng + box)))
    rounds: dict[str, float] = {}
    for h in homes:
        away = _metres(prop, h)
        if away <= NEAR_METRES:
            rounds[h.round_key] = min(away, rounds.get(h.round_key, away))
    found = []
    for key in sorted(rounds, key=rounds.get):
        bins = {c: b for c, b in _councils_own(db, key, today).items()
                if c != "garden" and any(d >= today for ds in b.values() for d in ds)}
        if bins:
            found.append(bins)
        if len(found) == NEAR_ASKED:
            break
    if len(found) < NEAR_NEEDED:
        return []
    ahead = [{c: {d for ds in b.values() for d in ds if d >= today} for c, b in bins.items()} for bins in found]
    if any(quorum.compare(a, b)[0] != "agree" for i, a in enumerate(ahead) for b in ahead[i + 1:]):
        return []
    out = []
    for cat, bins in found[0].items():
        if cat not in KINDS or len(bins) != 1 or not all(cat in other for other in found):
            continue
        rule = _as_rule(next(iter(bins.values())), today)
        if rule:
            out.append(Suggestion(cat, rule, min(ahead[0][cat])))
    return sorted(out, key=lambda s: list(KINDS).index(s.category))


def _as_rule(dates: set[date], today: date) -> dict | None:
    """The council's dates as a day, how often and which week, with what Christmas moves. None unless
    that gives back exactly the dates we started from."""
    moved = moved_dates(dates)
    usual = sorted((dates - set(moved.values())) | set(moved))
    gaps = {(b - a).days for a, b in zip(usual, usual[1:], strict=False)}
    often = next((k for k, (_, weeks) in OFTEN.items() if gaps == {7 * weeks}), None)
    if often is None or len(usual) < 3:  # one gap could be the one Christmas stretched
        return None
    rule = {"days": [list(DAYS)[usual[0].weekday()]], "frequency": often, "anchor": usual[-1].isoformat(),
            "moves": {a.isoformat(): b.isoformat() for a, b in moved.items()}}
    ahead = sorted(d for d in dates if d >= today)
    return rule if ahead and expand_rule(rule, today, (ahead[-1] - today).days) == ahead else None


def on_the_map(prop: Property | None, today: date | None = None) -> list[Suggestion]:
    """What the council's own map says for this home, with its next date the way Christmas moves it."""
    today = today or _today()
    out = []
    for b in council_maps.look(prop, today):
        moves = {**holidays.council_moves(prop.council.gss_code, b.category), **b.rule["moves"]}
        ahead = [d for d in expand_rule({**b.rule, "moves": moves}, today, 40) if d > today]
        if ahead:
            out.append(Suggestion(b.category, b.rule, ahead[0]))
    return out


def saved_for(db: Session, prop: Property | None, today: date | None = None) -> list[Suggestion]:
    """What the council told us about this postcode earlier. Not for flats, which mostly share bins, and
    not when the next date is in a holiday week and we can't say where it goes."""
    today = today or _today()
    if prop is None or prop.parent_uprn or council_maps._SHARED.search(prop.address_line or ""):
        return []
    found = saved_days.for_home(db, prop, today)
    out = []
    for kind, rule in (found[1] if found else {}).items():
        moves = holidays.council_moves(prop.council.gss_code, kind)
        usual = next(iter(expand_rule(rule, today + timedelta(days=1), 40)))
        for first, last in saved_days.BREAKS:
            if first <= usual <= last and not (moves and (first, last) == saved_days.CHRISTMAS):
                return []
        out.append(Suggestion(kind, rule, next(iter(expand_rule({**rule, "moves": moves}, today + timedelta(days=1), 60)))))
    return sorted(out, key=lambda s: list(KINDS).index(s.category))


def for_this_home(db: Session, prop: Property | None) -> tuple[list[Suggestion], str]:
    """Its days while the council's checker is down, and where they're from: "map" or "saved"."""
    found = on_the_map(prop)
    return (found, "map") if found else (saved_for(db, prop), "saved")


def _offer(db: Session, prop: Property | None) -> tuple[list[Suggestion], str]:
    """Days to ask them about, and where they're from: "map", "saved" or "nearby"."""
    found, where = for_this_home(db, prop)
    return (found, where) if found else (nearby(db, prop), "nearby")


# ---- the questions -------------------------------------------------------------------------------

def _reply(text: str, **kw):
    from app.services.reminders import Reply

    return Reply(text, **kw)


SHARED_BINS = "If you share big bins with your neighbours, your days could be different."


def start(db: Session, user: User, joining: bool = False):
    """The first question, for somebody with no bins. joining: they're still signing up here.
    It doesn't say whose fault it is: on 23 Dec 2026 people were told Guildford's website wasn't answering,
    and it was us."""
    from app.services.reminders import council_name
    from app.services.wa_signup import P

    council = _council(user)
    who = council_name(user) or "your council"
    wait = can_wait(council)
    why = f"I couldn't get your bin days from {who} just now." if wait else f"I can't look up bin days at {who}."
    another = [(P + "restart", "Different address")] if joining else []
    found, where = _offer(db, user.property)
    if found:
        lines = [f"*{KINDS[s.category]}*: {_every(s.rule)}. Next: {_say(s.next)}" for s in found]
        intro = {"map": f"{who}'s bin checker is down, but its map has your home:",
                 "saved": f"{why} But I'd already saved your street's:",
                 "nearby": f"{why} But I do have them for the streets around you:"}[where]
        ask = "Same for you?" if where == "nearby" else f"{SHARED_BINS} Is this right?"
        return _reply(f"{intro}\n\n" + "\n".join(lines) + f"\n\n{ask}",
                      buttons=[(T + "near", "Yes, same for me" if where == "nearby" else "Yes, that's right"),
                               (T + "kinds", "No, I'll tell you"), *another])
    text = f"{why} If you know your days, tell me here. It takes a few taps."
    if wait:
        text += " Or I'll keep trying, and message you when I have them."
    return _reply(text, buttons=[(T + "kinds", "Tell you my days"),
                                 *([(T + "wait", "Wait for them")] if wait else []), *another])


def _kinds(day: str = ""):
    tail = f":{day}" if day else ""
    text = f"Which bin goes out on {DAYS[day]}?" if day else "Which bin? We'll do them one at a time."
    return _reply(text, list_button="Pick a bin",
                  sections=[("Bins", [(f"{T}bin:{k}{tail}", name, "") for k, name in KINDS.items()])])


def _days(kind: str):
    return _reply(f"{KINDS[kind]}: which day does it go out in a normal week?", list_button="Pick a day",
                  sections=[("Collection day", [(f"{T}day:{kind}:{k}", v, "") for k, v in DAYS.items()])])


def _often(kind: str, day: str):
    return _reply(f"{KINDS[kind]} on {DAYS[day]}s. How often?", list_button="How often",
                  sections=[("How often", [(f"{T}often:{kind}:{day}:{k}", name, "") for k, (name, _) in OFTEN.items()])])


def _weeks(user: User, kind: str, day: str, often: str):
    """Which week it's on, as real dates. A date Christmas moves says where it goes, so nobody picks
    the wrong week because the lorry isn't coming on the usual day."""
    first = _today() + timedelta(days=1)
    first += timedelta(days=(list(DAYS).index(day) - first.weekday()) % 7)
    council = _council(user)
    moves = holidays.council_moves(council.gss_code if council else None, kind)
    rows = []
    for n in range(OFTEN[often][1]):
        d = first + timedelta(weeks=n)
        to = moves.get(d.isoformat(), d.isoformat())
        note = "" if to == d.isoformat() else f"Goes out {_say(date.fromisoformat(to))}, for Christmas" if to \
            else "No collection that day, for Christmas"
        rows.append((f"{T}week:{kind}:{day}:{often}:{d:%Y%m%d}", _say(d), note))
    return _reply(f"Which of these {DAYS[day]}s is a {KINDS[kind].lower()} week?", list_button="Pick a date",
                  sections=[("Dates", rows)])


def _every(rule: dict) -> str:
    return f"{OFTEN[rule['frequency']][0].lower()} on {DAYS[rule['days'][0]]}"


def tap(db: Session, user: User, arg: str):
    """What they tapped, without the "give:". None when it isn't one of ours."""
    step, *rest = arg.split(":")
    kind, day, often, week = [*rest, "", "", "", ""][:4]
    if step == "bin" and kind in KINDS:
        return _often(kind, day) if day in DAYS else _days(kind)
    if step == "day" and kind in KINDS and day in DAYS:
        return _often(kind, day)
    if step == "often" and kind in KINDS and day in DAYS and often in OFTEN:
        return _save(db, user, kind, day, often, None) if often == "weekly" else _weeks(user, kind, day, often)
    if step == "week" and kind in KINDS and day in DAYS and often in OFTEN:
        try:
            anchor = datetime.strptime(week, "%Y%m%d").date()
        except ValueError:
            return _weeks(user, kind, day, often)
        if list(DAYS)[anchor.weekday()] != day:
            return _weeks(user, kind, day, often)
        return _save(db, user, kind, day, often, anchor)
    if step == "near":
        return _same_as_nearby(db, user)
    if step == "wait":
        return _reply("OK. I'll keep asking, and message you the moment I have your days. If you'd rather "
                      "not wait, message \"add a bin\" any time.")
    if step == "done":
        return _done(db, user)
    return _kinds()


# ---- keeping what they said ----------------------------------------------------------------------

_MORE = [(T + "kinds", "Add another bin"), (T + "done", "That's all")]


def _save(db: Session, user: User, kind: str, day: str, often: str, anchor: date | None):
    from app.services.reminders import rebuild_reminders

    s = _put(db, user, kind, {"days": [day], "frequency": often, "anchor": anchor and anchor.isoformat()})
    rebuild_reminders(db, user)
    analytics.track(user, "bin_given_in_chat", category=kind, frequency=often, how="told")
    return _reply(f"Got it. {s.label}: {_every(s.override_rule)}.{_next(db, user, [s])}", buttons=_MORE)


def _same_as_nearby(db: Session, user: User):
    from app.services.reminders import rebuild_reminders

    found, where = _offer(db, user.property)
    if not found or not _wants_days(db, user):  # an old button: they've gone away, or have their bins now
        return _kinds()
    bins = [_put(db, user, s.category, s.rule) for s in found]
    rebuild_reminders(db, user)
    for s in found:
        analytics.track(user, "bin_given_in_chat", category=s.category, frequency=s.rule["frequency"], how=where)
    return _reply(f"Got it.{_next(db, user, bins)}", buttons=_MORE)


def _wants_days(db: Session, user: User) -> bool:
    """No days from the council for this home, so what they say stands in for them."""
    return user.property is not None and not round_has_calendar(db, user.property.round_key)


def _put(db: Session, user: User, kind: str, rule: dict) -> UserBinSetting:
    """Keep a bin they told us about. Telling us about the same one again puts it right; one of a kind
    the council already gives them is an extra bin, and is called that."""
    if _wants_days(db, user) and can_wait(_council(user)):
        rule = {**rule, STAND_IN: True}
    if user.status == UserStatus.active and not user.bin_settings:  # on, and waiting until now
        from app.services import inbox

        inbox.announce_days(db, user, "told")
    mine = [b for b in user.bin_settings if b.category.value == kind]
    councils = any(b.bin_type_id for b in mine)
    label = f"Extra {KINDS[kind].lower()}" if councils else KINDS[kind]
    s = next((b for b in mine if not b.bin_type_id and b.label == label), None)
    if s is None:
        s = UserBinSetting(label=label, category=BinCategory(kind))
        user.bin_settings.append(s)
    s.enabled, s.override_rule = True, rule
    db.flush()
    return s


def _next(db: Session, user: User, bins: list[UserBinSetting]) -> str:
    """" Next: Tue 29 Dec." and, over Christmas, whether that allows for it."""
    from app.services.reminders import council_name, send_at_for

    today = _today()
    dates = {s.label: next((d for d in resident_dates(db, user.property, s) if d > today), None) for s in bins}
    coming = sorted({d for d in dates.values() if d})
    if not coming:
        return ""
    text = f" Next: {_say(coming[0])}."
    if len(dates) > 1:
        text = " Next: " + ", ".join(f"{label} {_say(d)}" for label, d in dates.items() if d) + "."
    council = _council(user)
    if coming[0] <= CHRISTMAS[1] and coming[-1] >= CHRISTMAS[0] \
            and not any(s.override_rule.get("moves") for s in bins) \
            and not holidays.has_table(council.gss_code if council else None):
        text += (f" I don't have {council_name(user) or 'your council'}'s Christmas changes, so check that one "
                 "with them.")
    now = datetime.now(ZoneInfo(user.timezone or "Europe/London"))
    if coming[0] == today + timedelta(days=1) and send_at_for(user, coming[0]) <= now:
        text += " That's tomorrow, so put it out tonight."
    return text


def _done(db: Session, user: User):
    from app.services.reminders import SETTINGS_BUTTON, _clock, _next_reminder, council_name

    if not any(b.enabled for b in user.bin_settings):
        return _kinds()
    text = f"All set. I'll message you at {_clock(user.reminder_time)} the evening before.{_next_reminder(db, user)}"
    if any((b.override_rule or {}).get(STAND_IN) for b in user.bin_settings):
        text += f" When {council_name(user) or 'your council'} answers, I'll check your days against theirs."
    return _reply(text, buttons=[SETTINGS_BUTTON])


# ---- in their own words --------------------------------------------------------------------------

_KIND_RES = [(k, re.compile(rf"\b({words})", re.IGNORECASE)) for k, words in (
    ("recycling", "recycl"), ("food", "food"), ("garden", "garden"), ("glass", "glass"), ("paper", "paper|card"),
    ("general", r"general|rubbish|refuse|household waste|landfill|residual"))]
_DAY_RE = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)(s|day|sday|nesday|rs|rsday|urday)?s?\b", re.IGNORECASE)
_OFTEN_RES = [("fortnightly", re.compile(r"\b(fortnight\w*|every (other|2|two|second)|alternate|bi-?weekly)\b", re.I)),
              ("three_weekly", re.compile(r"\b(every (3|three|third))\b", re.I)),
              ("four_weekly", re.compile(r"\b(every (4|four|fourth)|monthly)\b", re.I)),
              ("weekly", re.compile(r"\b(weekly|every week|each week|once a week)\b", re.I))]
ADD_RE = re.compile(r"\badd\b[^.?!]{0,30}\b(bins?|caddy|box|recycling|collections?)\b", re.IGNORECASE)


def _their_postcode(user: User, text: str) -> bool:
    """Is this their own postcode, with little else said? Another one could be a move, or a relative's."""
    text = " ".join(text.split())
    found = POSTCODE.findall(text)
    return (len(found) == 1 and len(POSTCODE.sub(" ", text).split()) <= 5 and user.property is not None
            and geo.normalise_postcode(found[0]) == user.property.postcode)


def said(db: Session, user: User, text: str):
    """"Can I add another bin?" from anybody, or "Rubbish is every other Tuesday" from somebody who has
    no bins yet: the next question, with what they've said already filled in. None when it's neither.
    Their own postcode, while they have no bins, is them asking us to start. On 23 Dec 2026 we'd asked
    somebody for it, switched them on before they answered, and then didn't know what it was.
    A colour alone isn't a kind of bin: a brown one is garden waste here and recycling next door."""
    waiting = not user.bin_settings
    kinds = [k for k, rx in _KIND_RES if rx.search(text)]
    days = {m.group(1).upper() for m in _DAY_RE.finditer(text)}
    if not ADD_RE.search(text) and not (waiting and days):
        on = user.status == UserStatus.active
        return start(db, user) if waiting and on and _their_postcode(user, text) else None
    kind = kinds[0] if len(kinds) == 1 else ""
    day = next(iter(days)) if len(days) == 1 else ""
    often = next((k for k, rx in _OFTEN_RES if rx.search(text)), "")
    if kind and day and often:
        return tap(db, user, f"often:{kind}:{day}:{often}")
    if kind and day:
        return _often(kind, day)
    return _days(kind) if kind else _kinds(day)


# ---- the council is back -------------------------------------------------------------------------

def adopt(db: Session, user: User, today: date | None = None) -> bool:
    """What they told us while their council was down agrees with what it says now (typed.look): its
    calendar takes over, with its own bin names, colours and Christmas dates. A bin they switched off
    stays off, and garden waste they never mentioned isn't switched on."""
    from app.services.reminders import rebuild_reminders
    from app.services.signup import mostly_unused

    today = today or _today()
    stand_ins = [s for s in user.bin_settings if not s.bin_type_id and (s.override_rule or {}).get(STAND_IN)]
    if not stand_ins or user.property is None or user.status != UserStatus.active:
        return False
    council = [b for b in schedule_for(db, user.property) if any(d >= today.isoformat() for d in b["dates"])]
    if not {s.category.value for s in stand_ins} <= {b["category"] for b in council}:
        return False  # it says nothing about one of them: theirs is all we have
    wanted = {}
    for s in stand_ins:
        wanted[s.category.value] = wanted.get(s.category.value, False) or s.enabled
        user.bin_settings.remove(s)
    have = {s.bin_type_id for s in user.bin_settings}
    unused = mostly_unused(db, [b["bin_type_id"] for b in council])
    for b in council:
        if b["bin_type_id"] in have:
            continue
        on = wanted.get(b["category"], b["category"] != "garden" and b["bin_type_id"] not in unused)
        user.bin_settings.append(UserBinSetting(bin_type_id=b["bin_type_id"], label=b["label"],
                                                category=BinCategory(b["category"]), enabled=on))
    db.add(ChangeLog(scope="user", scope_id=user.id, kind="council_took_over",
                     diff={"kinds": sorted(wanted)}))
    db.flush()
    rebuild_reminders(db, user)
    return True
