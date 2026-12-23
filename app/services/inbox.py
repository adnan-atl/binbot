"""
The team inbox in Slack. Messages Binjamin can't answer (and "talk to a human" requests, and
wrong-day reports) are posted to SLACK_INBOX_CHANNEL with what's needed to reply: street,
status, reminder time, bins. One thread per resident.

Anyone in the channel (or Claude, when tagged) writes a reply in the thread. Pictures attached to
a reply (JPEG or PNG) go too, with the reply's text as the caption; the Slack app needs the
files:read scope to fetch them. A ✅ reaction on a reply sends it to the resident on WhatsApp, as Binjamin, once. Nothing reaches a resident
without a person's ✅. WhatsApp only delivers free text within 24 hours of their last message,
so after that the thread says it couldn't send.

Off (no-op) without SLACK_BOT_TOKEN. Slack is never allowed to break a WhatsApp reply: every
call is wrapped and logged.
"""
import hashlib
import json
import hmac
import html
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import session_factory
from app.models import ChangeLog, InboxReply, InboxThread, Outbox, Reminder, ReminderStatus, User, UserStatus
from app.providers.messaging import send_image, send_message
from app.services import unasked

log = logging.getLogger(__name__)

THREAD_DAYS = 7  # a new message after this long starts a new thread
WINDOW = timedelta(hours=24)  # WhatsApp's free-reply window
TALK_OVER = timedelta(minutes=30)  # this long after our last answer, the conversation has ended
APPROVE = {"white_check_mark", "heavy_check_mark", "ballot_box_with_check"}  # ✅ ✔️ ☑️
OWN_BINS = {"exclamation", "heavy_exclamation_mark"}  # ❗ on a reply: it puts their own bins right, so it goes whatever they've had (services/unasked.py)
NO_ANSWER = {"ok_hand"}  # 👌 on a resident's thread: nothing to add, so nobody's waiting (jobs.answered)
ASKS = {"unrecognised", "human", "wrong_day", "signup", "xmas_ask"}  # what's posted that someone has to answer
IMAGE_TYPES = {"image/jpeg", "image/png"}  # what WhatsApp takes as a picture
IMAGE_MAX = 5 * 1024 * 1024
CAPTION_MAX = 1024

HUMAN_RE = re.compile(r"\b(human|real person|actual person|speak to (someone|somebody|a person)|"
                      r"talk to (someone|somebody|a person)|(speak|talk|chat) to (an? )?agent|live agent|"
                      r"agent please|customer service)\b", re.I)
HANDED_OVER = "I've passed this on to the team. Someone will reply here soon."


def enabled() -> bool:
    return bool(get_settings().slack_bot_token)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d is not None and d.tzinfo is None else d


# ---- Slack Web API ----------------------------------------------------------------------------

def _api(method: str, **body) -> dict:
    """One Slack Web API call. Returns the JSON (ok: false on any failure, never raises)."""
    try:
        r = httpx.post(f"https://slack.com/api/{method}", json=body, timeout=6,
                       headers={"Authorization": f"Bearer {get_settings().slack_bot_token}"})
        data = r.json()
    except Exception as e:  # network, bad JSON
        log.warning("slack %s failed: %s", method, e)
        return {"ok": False, "error": str(e)[:200]}
    if not data.get("ok"):
        log.warning("slack %s: %s", method, data.get("error"))
    return data


def _get(method: str, **params) -> dict:
    try:
        r = httpx.get(f"https://slack.com/api/{method}", params=params, timeout=6,
                      headers={"Authorization": f"Bearer {get_settings().slack_bot_token}"})
        return r.json()
    except Exception as e:
        log.warning("slack %s failed: %s", method, e)
        return {"ok": False, "error": str(e)[:200]}


def _download(url: str) -> bytes | None:
    """A file attached in Slack (needs the files:read scope). None if Slack won't give it."""
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True,
                      headers={"Authorization": f"Bearer {get_settings().slack_bot_token}"})
    except Exception as e:
        log.warning("slack file download failed: %s", e)
        return None
    # Without the scope Slack answers with its sign-in page instead of the file
    if r.status_code >= 300 or r.headers.get("content-type", "").startswith("text/html"):
        log.warning("slack file download: %s %s", r.status_code, r.headers.get("content-type"))
        return None
    return r.content


_me: dict = {}


def _identity() -> dict:
    """Our own bot's user and bot ids (so we never send our own context posts to residents)."""
    if not _me:
        data = _api("auth.test")
        if data.get("ok"):
            _me.update(user_id=data.get("user_id"), bot_id=data.get("bot_id"))
    return _me


def signature_ok(raw: bytes, ts: str | None, sig: str | None, now: float | None = None) -> bool:
    """Slack signs each request: v0=HMAC-SHA256("v0:<timestamp>:<body>", signing secret)."""
    secret = get_settings().slack_signing_secret
    if not secret or not ts or not sig:
        return False
    try:
        if abs((now or time.time()) - int(ts)) > 300:  # replayed or very late
            return False
    except ValueError:
        return False
    expected = "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + raw,
                                hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


# ---- residents → Slack ------------------------------------------------------------------------

def note_inbound(db: Session, phone: str) -> None:
    """They messaged us: the 24-hour reply window is open from now."""
    u = db.scalar(select(User).where(User.phone_e164 == phone))
    if u is not None:
        u.last_inbound_at = _now()
        db.commit()


def wants_human(text: str) -> bool:
    return bool(HUMAN_RE.search(text or ""))


def in_conversation(db: Session, phone: str) -> bool:
    """The team replied to them in the last 24 hours: their next message is for the team, so
    Binjamin doesn't answer it with the usual menu."""
    if not enabled():
        return False
    since = _now() - WINDOW
    return bool(db.scalar(select(InboxReply.id).join(InboxThread,
                                                     InboxReply.thread_id == InboxThread.id)
                          .where(InboxThread.phone_e164 == phone, InboxReply.sent_at >= since)))


def talking(db: Session, user: User, now: datetime | None = None) -> bool:
    """They're waiting for an answer, or had one in the last half hour: not the moment for anything they
    didn't ask for (a street list, the family question, "share me"). It waits until they're done."""
    from app.services import jobs

    now, waiting = now or _now(), {r.scope_id.split(":", 1)[1] for r in jobs.open_jobs(db, "reply")}
    if waiting and db.scalar(select(InboxThread.id).where(InboxThread.phone_e164 == user.phone_e164,
                                                          InboxThread.id.in_(waiting)).limit(1)):
        return True
    return bool(db.scalar(select(Outbox.id).where(
        Outbox.to_phone == user.phone_e164, Outbox.kind.in_(("team_reply", "correction")), Outbox.error.is_(None),
        Outbox.created_at > now - TALK_OVER).limit(1)))


def post(db: Session, phone: str, text: str, reason: str = "unrecognised") -> None:
    """Put a resident's message in the inbox (reason: unrecognised | human | wrong_day | signup).
    Runs off the webhook's clock; tests and demo mode run it straight away."""
    if not enabled():
        return
    if get_settings().demo_mode:
        _post(phone, text, reason)
    else:
        threading.Thread(target=_post, args=(phone, text, reason), daemon=True).start()


_LABEL = {"unrecognised": "New message", "human": ":rotating_light: Wants a person",
          "wrong_day": "Wrong collection day", "signup": "Message during sign-up",
          "family": "Wants the bins for family", "xmas_list": "New sign-up",
          "xmas_ask": ":rotating_light: Asked for their Christmas days, and ours look wrong",
          "xmas_answered": "Asked for their Christmas days (Binjamin gave the ones we hold)"}


def _post(phone: str, text: str, reason: str) -> None:
    db = session_factory()()
    try:
        s = get_settings()
        quoted = "\n".join("> " + line for line in (text.strip() or "(empty)").splitlines())
        since = _now() - timedelta(days=THREAD_DAYS)
        thread = db.scalar(select(InboxThread).where(InboxThread.phone_e164 == phone,
                                                     InboxThread.last_at >= since)
                           .order_by(InboxThread.last_at.desc()))
        if thread is not None:
            data = _api("chat.postMessage", channel=thread.channel, thread_ts=thread.thread_ts,
                        text=f"*{_LABEL.get(reason, 'New message')}*\n{quoted}",
                        reply_broadcast=reason == "human", unfurl_links=False)
            if data.get("ok"):
                thread.last_at = _now()
                db.commit()
        else:
            user = db.scalar(select(User).where(User.phone_e164 == phone))
            card = f"*{_LABEL.get(reason, 'New message')}* · {context(db, user, phone)}\n{quoted}"
            data = _api("chat.postMessage", channel=s.slack_inbox_channel, text=card,
                        unfurl_links=False, unfurl_media=False)
            if data.get("ok"):
                thread = InboxThread(phone_e164=phone, channel=data["channel"], thread_ts=data["ts"])
                db.add(thread)
                db.commit()
        if data.get("ok") and reason in ASKS:
            from app.services import jobs

            jobs.asked(db, thread, data["ts"])
    except Exception:
        log.exception("inbox post failed")
        db.rollback()
    finally:
        db.close()


# ---- sign-ups tracker ------------------------------------------------------------------------

LATE = timedelta(hours=2)  # joining takes minutes: switched on later than this, they'd been stuck

def announce_signup(db: Session, user: User, via: str = "website") -> None:
    """Post a new sign-up alert to SLACK_SIGNUPS_CHANNEL (public or private: the Binjamin app just
    has to be in it) the moment their reminders go on, with the running total. Off without a
    token."""
    s = get_settings()
    if not enabled() or not s.slack_signups_channel:
        return
    try:
        text = signup_card(db, user, via)
    except Exception:
        log.exception("sign-up card failed")
        return
    if s.demo_mode:
        _api("chat.postMessage", channel=s.slack_signups_channel, text=text, unfurl_links=False)
    else:
        threading.Thread(target=_api, args=("chat.postMessage",), daemon=True,
                         kwargs={"channel": s.slack_signups_channel, "text": text,
                                 "unfurl_links": False}).start()


def signup_card(db: Session, user: User, via: str) -> str:
    """The alert, the running total, their council and how long the checker made them wait."""
    from sqlalchemy import func

    from app.adapters.registry import BLOCKED

    total = db.scalar(select(func.count()).select_from(User)
                      .where(User.status == UserStatus.active)) or 0
    lines = [f":tada: New sign-up! That's {total} on {get_settings().brand_name}."]
    council = user.property.council.name if user.property and user.property.council else ""
    secs, source = user.lookup_seconds, user.lookup_source
    # Days that came from the council after all: how the first try went is old news
    theirs = any(getattr(b, "bin_type_id", None) for b in getattr(user, "bin_settings", None) or [])
    never_asked = source == "manual" and not theirs and getattr(getattr(user.property, "council", None), "gss_code", None) in BLOCKED
    wait = ("" if secs is None else
            "their council doesn't let us look, " + ("so they typed their bins in" if getattr(user, "bin_settings", 0)
                                                     else "and they haven't typed any bins in") if never_asked else
            "their council isn't answering, so their days come later" if source == "manual" and not getattr(user, "bin_settings", 0) else
            f"checker failed after {secs:.0f}s, bins added by hand" if source == "manual" and not theirs else
            "no days from the council at first, but it has them now" if source == "manual" else
            "days from the council's map, as its checker is down" if source == "map" else
            "days we'd saved for their street, as the council isn't answering" if source == "saved" else
            f"instant (a neighbour's calendar)" if source == "neighbours" and secs < 2 else
            f"checker took {secs:.0f}s")
    # What they did by hand, most worth a look first: a bin the council didn't list, a day
    # they changed (they disagree with the council), or only how often (the council publishes
    # just the next date, so every resident there is asked: routine).
    from app.models import UserBinSetting
    from app.services.schedule import follows_council_days

    added = changed = often = 0
    rk = getattr(user.property, "round_key", None)
    for b in (db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == user.id))
              if getattr(user, "id", None) else []):
        if b.bin_type_id is None:
            added += 1
        elif b.override_rule and rk and follows_council_days(db, rk, b.bin_type_id, b.override_rule):
            often += 1
        elif b.override_rule:
            changed += 1
    s_ = lambda n: "" if n == 1 else "s"
    edited = "" if source in ("manual", "map", "saved") and not theirs else ", ".join(x for x in (
        f"{added} bin{s_(added)} added by hand" if added else "",
        f"day changed on {changed} bin{s_(changed)}" if changed else "",
        f"how often set on {often} bin{s_(often)}" if often else "") if x)
    detail = " · ".join(x for x in (council, wait, edited, _switched_on_late(user)) if x)
    if detail:
        lines.append(detail)
    return "\n".join(lines)


def _switched_on_late(user: User) -> str:
    """For somebody who's been stuck: when they joined, so the alert doesn't read as somebody new."""
    joined = _aware(getattr(user, "created_at", None))
    if joined is None or _now() - joined < LATE:
        return ""
    return f"joined {joined.astimezone(ZoneInfo(get_settings().timezone)):%a %-d %b at %H:%M}, only switched on now"


def announce_days(db: Session, user: User, how: str) -> None:
    """Somebody who joined with no bin days has them now, so the last word on them in the sign-ups channel
    isn't that they're waiting. how: "council", or "told" when they gave us them in the chat."""
    s = get_settings()
    if not enabled() or not s.slack_signups_channel:
        return
    council = user.property.council.name if user.property and user.property.council else "their council"
    joined = _aware(user.created_at)
    text = (f":white_check_mark: Bin days for …{(user.phone_e164 or '')[-4:]}, who joined without any "
            f"{joined.astimezone(ZoneInfo(s.timezone)):%a %-d %b at %H:%M}: "
            + (f"{council} has them now." if how == "council" else f"they've told us them in the chat ({council})."))
    if s.demo_mode:
        _api("chat.postMessage", channel=s.slack_signups_channel, text=text, unfurl_links=False)
    else:
        threading.Thread(target=_api, args=("chat.postMessage",), daemon=True,
                         kwargs={"channel": s.slack_signups_channel, "text": text,
                                 "unfurl_links": False}).start()


# ---- address lookup down ----------------------------------------------------------------------

_address_alert_at = 0.0


def alert_address_lookup_failed(postcode: str, errors: list[str]) -> None:
    """Every address provider errored (bad key, out of credit, outage), so residents get no
    address list and have to type their house. Tag the team, at most once an hour. Postcode
    district only."""
    global _address_alert_at
    import time

    s = get_settings()
    if not enabled() or not s.slack_alerts_channel or time.time() - _address_alert_at < 3600:
        return
    _address_alert_at = time.time()
    district = (postcode or "").split(" ")[0]
    text = "\n".join([f":house: *Address lookup failing* {s.slack_alert_mention}".rstrip(),
                      f"No address list for {district}: residents are typing their house instead.",
                      *[f"`{e}`" for e in errors]])
    if s.demo_mode:
        _api("chat.postMessage", channel=s.slack_alerts_channel, text=text, unfurl_links=False)
    else:
        threading.Thread(target=_api, args=("chat.postMessage",), daemon=True,
                         kwargs={"channel": s.slack_alerts_channel, "text": text,
                                 "unfurl_links": False}).start()


# ---- slow council lookups ---------------------------------------------------------------------

def alert_slow_lookup(prop, secs: float, source: str, error: str | None) -> None:
    """A sign-up's council lookup was slow or failed. A failure is a job (services/jobs.py): one per
    council, however many people it happens to, off the board once the council answers again. A slow
    one that worked is only in the nightly report (User.lookup_seconds). Postcode district only."""
    if not error or prop.council is None:
        return
    district = (prop.postcode or "").split(" ")[0]
    if get_settings().demo_mode:
        _lookup_job(prop.council.id, district, error)
    else:
        threading.Thread(target=_lookup_job, args=(prop.council.id, district, error), daemon=True).start()


def _lookup_job(council_id: str, district: str, error: str) -> None:
    from app.models import Council
    from app.services import jobs

    db = session_factory()()
    try:
        jobs.lookup_failed(db, db.get(Council, council_id), district, error)
    except Exception:
        log.exception("lookup job failed")
        db.rollback()
    finally:
        db.close()


def _send_error(raw: str | None) -> str:
    """Meta's error JSON as one readable line: '(#132001) Template name does not exist in the
    translation: template name (bin_reminder) does not exist in en_GB'."""
    try:
        e = json.loads(raw or "")["error"]
        msg = e.get("message", "")
        detail = (e.get("error_data") or {}).get("details", "")
        return f"{msg}: {detail}" if detail and detail not in msg else msg or str(raw)
    except Exception:
        return str(raw or "unknown error")


def hold_move(db: Session, prop, lines: list[tuple[str, str, str]], users: list) -> dict | None:
    """The council site shows a move outside a bank-holiday week (monitor.expected_move): post
    it to SLACK_ALERTS_CHANNEL instead of telling residents. A ✅ on that post tells them.
    Returns {"channel", "ts"} of the post, or None if Slack is off or the post failed."""
    s = get_settings()
    if not enabled() or not s.slack_alerts_channel:
        return None
    phones = [u.phone_e164 for u in users if u.phone_e164]
    council = prop.council.name if prop.council else ""
    where = " · ".join(x for x in (_street(users[0]) if users else "", council) if x)
    n = len(phones)
    text = "\n".join(
        [f":warning: *Council site shows a moved collection, outside a bank-holiday week* · {where}"]
        + [f"• {label}: {frm} → {to}" for label, frm, to in lines]
        + [f"Residents on this round: {n} (" + ", ".join("…" + p[-4:] for p in phones[:8])
           + (", …" if n > 8 else "") + ")",
           "Reminders already follow the new dates. Check the council site: if it's a real "
           "move, ✅ this message to tell them. If it's a glitch, leave it."])
    data = _api("chat.postMessage", channel=s.slack_alerts_channel, text=text,
                unfurl_links=False, unfurl_media=False)
    if not data.get("ok"):
        return None
    return {"channel": data.get("channel"), "ts": data.get("ts")}


def alert_failed_reminders(db: Session, failures: list) -> None:
    """Reminders that still didn't send after their retries: one message to SLACK_ALERTS_CHANNEL
    tagging the team, so someone can look at it the same evening (a template not approved, an
    expired token, a number that left WhatsApp). failures: (Reminder, error) pairs. Street and
    district plus the number's last four digits, never the full number or house."""
    s = get_settings()
    if not enabled() or not s.slack_alerts_channel or not failures:
        return
    n = len(failures)
    lines = [f":rotating_light: *{n} reminder{'s' if n != 1 else ''} didn't send* "
             f"(gave up after retrying) {s.slack_alert_mention}".rstrip()]
    for r, err in failures[:10]:
        user = db.get(User, r.user_id)
        council = user.property.council.name if user and user.property and user.property.council else ""
        bins = ", ".join(b.get("label", "") for b in r.bins)
        where = " · ".join(x for x in (_street(user), council) if x)
        lines.append(f"• …{(user.phone_e164 or '')[-4:] if user else '????'} · {where} · {bins} "
                     f"for {r.collection_date.strftime('%a %-d %b')}\n   `{_send_error(err)[:200]}`")
    if n > 10:
        lines.append(f"…and {n - 10} more")
    _api("chat.postMessage", channel=s.slack_alerts_channel, text="\n".join(lines),
         unfurl_links=False)


def alert_reminder_watchdog(db: Session, gaps: list, stuck: list, dry: list = ()) -> None:
    """The reminder watchdog found something that will cost someone a reminder: a collection in the
    next two days with none booked, or one past its time that the dispatcher never picked up. Tags
    the team, about the same people at most every 6 hours, deploy or no deploy. A calendar that has
    run dry costs nobody a reminder yet: that's a job (jobs.run_dry). Street, council and the last
    four digits only."""
    s = get_settings()
    if not enabled() or not s.slack_alerts_channel or not (gaps or stuck):
        return
    about = hashlib.sha256(f"{sorted((u.id, d) for u, d in gaps)}|{sorted(r.id for r in stuck)}".encode()).hexdigest()[:16]
    now = datetime.now(timezone.utc)
    if db.scalar(select(ChangeLog.id).where(ChangeLog.kind == "watchdog_said", ChangeLog.scope_id == about,
                                            ChangeLog.detected_at > now - timedelta(hours=6)).limit(1)):
        return
    db.add(ChangeLog(scope="job", scope_id=about, kind="watchdog_said", diff={}))
    db.commit()

    def who(user):
        council = user.property.council.name if user.property and user.property.council else ""
        return f"…{(user.phone_e164 or '')[-4:]} · " + " · ".join(x for x in (_street(user), council) if x)

    lines = [f":rotating_light: *Reminder watchdog* {s.slack_alert_mention}".rstrip()]
    if gaps:
        lines.append(f"*{len(gaps)} collection{'s' if len(gaps) != 1 else ''} in the next 2 days with no "
                     f"reminder booked* (the hourly top-up should have caught these):")
        lines += [f"• {who(u)} for {d.strftime('%a %-d %b')}" for u, d in gaps[:10]]
    if stuck:
        lines.append(f"*{len(stuck)} reminder{'s' if len(stuck) != 1 else ''} past their time and not sent* "
                     f"(is the worker running?):")
        lines += [f"• {who(db.get(User, r.user_id))} for {r.collection_date.strftime('%a %-d %b')}, "
                  f"due {r.send_at.strftime('%-d %b %H:%M')}" for r in stuck[:10]]
    _api("chat.postMessage", channel=s.slack_alerts_channel, text="\n".join(lines), unfurl_links=False)


def alert_binfluencer(db: Session, user: User, total: int) -> None:
    """A resident has just had their BINFLUENCER_AT-th neighbour join with their link. Tell the
    team. Street, council and the last four digits only."""
    s = get_settings()
    if not enabled() or not s.slack_alerts_channel or user is None:
        return
    council = user.property.council.name if user.property and user.property.council else ""
    who = f"…{(user.phone_e164 or '')[-4:]} · " + " · ".join(x for x in (_street(user), council) if x)
    text = (f":tada: *New Binfluencer* {s.slack_alert_mention}".rstrip()
            + f"\n{who} now has {total} neighbours signed up with their link.")
    _api("chat.postMessage", channel=s.slack_alerts_channel, text=text, unfurl_links=False)


def _street(user: User | None) -> str:
    """Street and postcode district, never the house number: 'Elm Road, E8'."""
    prop = user.property if user else None
    if prop is None:
        return "not signed up yet"
    parts = [p.strip() for p in (prop.address_line or "").split(",") if p.strip()]
    parts = [p for p in parts if not re.search(r"\d", p) or re.search(r"[A-Za-z]{3,}", p)]
    street = next((re.sub(r"^(flat|apartment|unit)?\s*[\w/-]*\d[\w/-]*\s+", "", p, flags=re.I)
                   for p in parts if re.search(r"[A-Za-z]{3,}", p)), "")
    if street.isupper():
        street = street.title()
    district = (prop.postcode or "").split(" ")[0]
    return ", ".join(x for x in (street, district) if x) or district


def context(db: Session, user: User | None, phone: str) -> str:
    """What the team needs to reply, on two or three lines."""
    from app.services.reminders import _clock

    tail = f"…{phone[-4:]}"
    if user is None:
        return f"not signed up · {tail}"
    council = user.property.council.name if user.property and user.property.council else ""
    status = {UserStatus.active: "reminders on", UserStatus.pending: "signing up",
              UserStatus.stopped: "reminders paused"}.get(user.status, user.status.value)
    since = user.created_at.strftime("%-d %b") if user.created_at else ""
    head = " · ".join(x for x in (_street(user), council, f"{status} since {since}" if since else status,
                                  f"{_clock(user.reminder_time)} the evening before"
                                  if user.status == UserStatus.active else "", tail) if x)
    lines = [head]
    if user.property:
        from app.services.signup import bins_out

        from app.models import BinCategory
        from app.services.normalize import PURPOSE, colour_of, council_purpose

        gss = user.property.council.gss_code if user.property.council else None
        bits = []
        for b in bins_out(db, user):
            if not b.enabled:
                continue
            when = "daily, no reminders" if b.daily else (
                f"next {datetime.fromisoformat(b.next).strftime('%a %-d %b')}" if b.next else "no date")
            # A colour-only name ("Brown bin") doesn't say what it's for: add what goes in it
            what = ""
            if colour_of(b.label.lower()) and re.fullmatch(r"\w+ (bin|box|bag|caddy|sack)s?", b.label.strip().lower()):
                what = b.purpose or council_purpose(b.label, gss) or PURPOSE.get(BinCategory(b.category), "")
            bits.append(f"{b.label}{f' – {what}' if what else ''} ({when})")
        if bits:
            lines.append("Bins: " + ", ".join(bits))
    last = db.scalar(select(Reminder).where(Reminder.user_id == user.id,
                                            Reminder.status != ReminderStatus.scheduled,
                                            Reminder.sent_at.is_not(None))
                     .order_by(Reminder.sent_at.desc()))
    if last is not None:
        lines.append(f"Last reminder: {last.collection_date.strftime('%a %-d %b')} collection"
                     + (f", they replied {last.reply}" if last.reply else ""))
    return "\n".join(lines)


# ---- Slack → residents ------------------------------------------------------------------------

# What Slack adds under a message Claude posts for someone: "*Sent using* <@U123|Claude>". Not part
# of the reply, so it never goes to the resident.
_SENT_USING = re.compile(r"\s*[*_]*Sent using[*_]*\s*(<@[A-Z0-9]+(\|[^>]*)?>|@?Claude)?[*_]*\s*$")
# :christmas_tree:, or :+1::skin-tone-3: (a name starting with a number needs a gap before it, so
# a time or a score isn't read as one)
_EMOJI = re.compile(r"(?:(?<![\w:])(?=:\d)|(?!:\d)):([a-z0-9_+'\-]+):(?::skin-tone-([2-6]):)?")


@lru_cache(maxsize=1)
def _emoji_table() -> dict[str, str]:
    path = Path(__file__).resolve().parent.parent / "data" / "slack_emoji.json"
    return {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k != "_note"}


def _emoji(m: re.Match) -> str:
    """Slack hands every emoji over as its name; WhatsApp would show the name as typed."""
    char = _emoji_table().get(m.group(1))
    if char is None:
        return m.group(0)  # not an emoji after all, or one only our Slack has
    if m.group(2):  # the skin tone goes straight after the first character
        char = char[0] + chr(0x1F3FB + int(m.group(2)) - 2) + char[1:].removeprefix("\ufe0f")
    return char


def to_whatsapp(text: str) -> str:
    """Slack's message format to WhatsApp's: links, mentions, emoji names and escapes. *bold*,
    _italic_ and ~strike~ mean the same in both."""
    t = _SENT_USING.sub("", text)
    t = re.sub(r"<@[A-Z0-9]+(\|[^>]*)?>", "", t)  # @mentions (e.g. of Claude)
    t = re.sub(r"<!(here|channel|everyone)[^>]*>", "", t)
    # Claude's Slack posts can cut a link's name short: "binjamin.uk/r/…"
    t = re.sub(r"<(https?://[^|>]+)\|([^>]+)>",
               lambda m: m.group(1) if m.group(2).rstrip("….") in m.group(1) else f"{m.group(2)} ({m.group(1)})", t)
    t = re.sub(r"<(https?://[^>]+)>", r"\1", t)
    t = re.sub(r"<mailto:([^|>]+)(\|[^>]+)?>", r"\1", t)
    t = t.replace("**", "*")  # markdown bold, if pasted
    # Not inside a link: https://example.org/a:100:b stays as it is
    t = "".join(part if part.startswith("http") else _EMOJI.sub(_emoji, part)
                for part in re.split(r"(https?://\S+)", t))
    return html.unescape(t).strip()


def handle_event(payload: dict) -> None:
    """An event from Slack (already signature-checked). A ✅ on a reply in a resident's thread
    sends it; 👌 anywhere in it says there's nothing to answer. Runs off the request; tests and demo
    mode run it straight away."""
    ev = payload.get("event") or {}
    if ev.get("type") != "reaction_added" or ev.get("reaction") not in APPROVE | OWN_BINS | NO_ANSWER:
        return
    item = ev.get("item") or {}
    if item.get("type") != "message":
        return
    do = _approve if ev["reaction"] in APPROVE else _put_right if ev["reaction"] in OWN_BINS else _no_answer
    if get_settings().demo_mode:
        do(item.get("channel", ""), item.get("ts", ""), ev.get("user", ""))
    else:
        threading.Thread(target=do, args=(item.get("channel", ""), item.get("ts", ""),
                                          ev.get("user", "")), daemon=True).start()


def ours(msg: dict) -> bool:
    """Our own bot's post in a thread: what the resident wrote, or a note of ours."""
    me = _identity()
    return bool((me.get("bot_id") and msg.get("bot_id") == me["bot_id"])
                or (me.get("user_id") and msg.get("user") == me["user_id"]))


def _no_answer(channel: str, ts: str, _who: str) -> None:
    from app.services import jobs

    db = session_factory()()
    try:
        thread = db.scalar(select(InboxThread).where(InboxThread.thread_ts == ts))
        if thread is None:
            found = _get("conversations.replies", channel=channel, ts=ts, limit=1, inclusive="true").get("messages") or []
            root = next((m.get("thread_ts") for m in found if m.get("ts") == ts), None)
            thread = root and db.scalar(select(InboxThread).where(InboxThread.thread_ts == root))
        if thread is not None:
            jobs.answered(db, thread, "nothing to answer")
    except Exception:
        log.exception("closing an inbox thread failed")
        db.rollback()
    finally:
        db.close()


def _put_right(channel: str, ts: str, approver: str) -> None:
    """❗ on a reply: what we told them about their own bins, put right. It goes like a ticked one, but
    never waits for the limit on what they didn't ask for."""
    _approve(channel, ts, approver, kind="correction")


def _approve(channel: str, ts: str, approver: str, kind: str = "team_reply") -> None:
    me = _identity()
    if approver and approver == me.get("user_id"):
        return
    db = session_factory()()
    try:
        if db.scalar(select(InboxReply.id).where(InboxReply.slack_ts == ts)):
            return  # already sent (a second ✅, or Slack retrying)
        from app.workers import monitor  # a held collection move (monitor.hold_move)
        said = monitor.approve_held_move(db, ts, approver) if kind == "team_reply" else None
        if said is not None:
            if said:
                _say(channel, ts, said)
            return
        from app.services import xmas_lists  # a Christmas list, checked and ready to go
        draft = xmas_lists.approve(db, ts, approver) if kind == "team_reply" else None
        if draft is not None:
            if draft[1]:
                _say(channel, draft[0], draft[1])
            return
        found = _get("conversations.replies", channel=channel, ts=ts, limit=1, inclusive="true")
        msgs = found.get("messages") or []
        msg = next((m for m in msgs if m.get("ts") == ts), None)
        if msg is None:
            return
        thread_ts = msg.get("thread_ts")
        if not thread_ts or thread_ts == ts:
            return  # the card itself, or a message outside a thread
        if ours(msg):
            return  # the resident's own words are never sent back to them
        thread = db.scalar(select(InboxThread).where(InboxThread.thread_ts == thread_ts))
        if thread is None:
            return
        text = to_whatsapp(msg.get("text", ""))
        files = msg.get("files") or []
        images = [f for f in files if f.get("mimetype") in IMAGE_TYPES]
        if not text and not images:
            _say(channel, thread_ts, "Not sent: there's nothing WhatsApp can take in that message "
                                     "(text, or a JPEG or PNG picture)." if files else
                 "Not sent: that message is empty.")
            return
        user = db.scalar(select(User).where(User.phone_e164 == thread.phone_e164))
        last_in = _aware(user.last_inbound_at) if user else None
        if user is None:
            _say(channel, thread_ts, "Not sent: this person deleted their account.")
            return
        if last_in is None or _now() - last_in > WINDOW:
            _say(channel, thread_ts, "Not sent: it's been more than 24 hours since they last "
                                     "messaged, so WhatsApp won't deliver a free reply. It'll go "
                                     "through if they message again.")
            return
        caption = text if images and len(text) <= CAPTION_MAX else ""
        why = unasked.why_not(db, thread.phone_e164, kind, len(images) + bool(text and not caption))
        if why:
            _say(channel, thread_ts, f"Not sent: {why}." + (
                " If this puts their own bins right, add :exclamation: to it and it goes."
                if kind == "team_reply" and user.status == UserStatus.active else ""))
            return
        pictures = []
        for f in images:
            if (f.get("size") or 0) > IMAGE_MAX:
                _say(channel, thread_ts, f"Not sent: {f.get('name') or 'the picture'} is over 5 MB, "
                                         "WhatsApp's limit. Try a smaller screenshot.")
                return
            data = _download(f.get("url_private_download") or f.get("url_private") or "")
            if data is None:
                _say(channel, thread_ts, "Not sent: I couldn't fetch the picture from Slack. The "
                                         "Slack app needs the files:read permission.")
                return
            pictures.append((data, f["mimetype"]))
        # The text is the first picture's caption when it fits (above), else it goes first on its own
        if text and not caption:
            row = send_message(db, thread.phone_e164, text[:4096], kind=kind)
            if row.error:
                db.rollback()
                _say(channel, thread_ts, f"Couldn't send: {row.error[:200]}")
                return
        for i, (data, mime) in enumerate(pictures):
            row = send_image(db, thread.phone_e164, data, mime, caption if i == 0 else "",
                             kind=kind)
            if row.error:
                db.commit()  # keep a record of anything that did go
                _say(channel, thread_ts, f"Couldn't send the picture: {row.error[:200]}")
                return
        db.add(InboxReply(thread_id=thread.id, slack_ts=ts, approved_by=approver or "?"))
        thread.last_at = _now()
        db.commit()
        _say(channel, thread_ts, f"Sent on WhatsApp :white_check_mark: (approved by <@{approver}>)")
        from app.services import jobs
        jobs.answered(db, thread)
        xmas_lists.corrected(db, user, text)  # a Christmas list put right by hand
    except Exception:
        log.exception("inbox approve failed")
        db.rollback()
    finally:
        db.close()


def _say(channel: str, thread_ts: str, text: str) -> None:
    _api("chat.postMessage", channel=channel, thread_ts=thread_ts, text=text)


def forget(db: Session, phone: str) -> None:
    """Account deletion: drop our records of their inbox threads. (Messages already in Slack
    stay under the workspace's own retention.)"""
    for t in db.scalars(select(InboxThread).where(InboxThread.phone_e164 == phone)):
        for r in db.scalars(select(InboxReply).where(InboxReply.thread_id == t.id)):
            db.delete(r)
        db.delete(t)
    db.flush()
