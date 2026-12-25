"""
Somebody has just joined and their council has given us no days for their home.

24 Dec 2026: two people joined from Elmbridge within a minute, its lookup down with its supplier's. One had no
bins at all and the other typed the wrong week. The server only went on asking the same dead lookup, the board
called it nothing to mend, and Adnan found both himself. The council's own map had their days all along.

So, every minute (watch), one job for each council (services/jobs.py, kind "days"):
  1. who joined in the last two hours and has no days, or only days they typed in that nothing can confirm
  2. two minutes later, if that's still so, Adnan is tagged, once for each person
  3. Claude is started to look for another way, once a day for each council however many people join there
  4. what it finds goes in the thread of that post, and Adnan is tagged again if it's something for him

Nobody's days are changed here and nobody is messaged.
"""
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.registry import BLOCKED
from app.core.config import get_settings
from app.models import ChangeLog, Outbox, User, UserStatus
from app.services import jobs, typed
from app.services.schedule import round_has_calendar

log = logging.getLogger(__name__)

KIND = "days"
JUST_JOINED = timedelta(hours=2)  # switched on this recently. Once they're on a job they stay until it's settled
SETTLE = timedelta(minutes=2)  # they may be telling us their days this minute
SEARCH_AGAIN = timedelta(hours=24)  # a council that's been searched isn't searched again for the next person
BETWEEN = timedelta(minutes=20)  # a supplier going down takes 40 councils with it: they share a run
READ_FOR = timedelta(hours=3)  # how long after it's started we look for what Claude found
FOR_ADNAN = re.compile(r"\W*for adnan\b", re.IGNORECASE)  # how a finding that needs him starts (skill find-days)

# Where a person can see a home's days when the lookup is down. For looking at by hand: Elmbridge's map
# asks automated visitors to keep out, so neither the server nor Claude opens it. Spelthorne's checker refuses
# our server, and opens for a person (25 Dec 2026).
BY_HAND = {"E07000207": "https://emaps.elmbridge.gov.uk/",
           "E07000213": "https://spelthorne-self.achieveservice.com/service/Waste_Collections"}

NONE, OWN = "no days yet", "typed their days in, and nothing confirms them"


def without(db: Session, user: User | None) -> str:
    """What's missing for this person, or nothing."""
    if user is None or user.status != UserStatus.active or not user.phone_e164 or user.property is None \
            or round_has_calendar(db, user.property.round_key):
        return ""
    if not user.bin_settings:
        return NONE
    if not typed.typed_bins(user) or user.lookup_source in ("map", "saved") or typed.was_checked(db, user):
        return ""  # the council's own word, by another way, or somebody has looked into it
    return OWN


def _just_joined(db: Session, now: datetime) -> list[User]:
    """By their welcome, not their sign-up: somebody who was stuck is switched on long after they joined."""
    return list(db.scalars(select(User).where(User.phone_e164.in_(select(Outbox.to_phone).where(
        Outbox.kind == "welcome", Outbox.created_at > now - JUST_JOINED)))))


def people(db: Session) -> set[str]:
    """User ids on a job here, so the board doesn't list them twice."""
    return {uid for r in jobs.open_jobs(db, KIND) for uid in r.diff.get("people", {})}


def _sync(db: Session, now: datetime) -> None:
    known = {uid: p for r in jobs.open_jobs(db, KIND) for uid, p in r.diff.get("people", {}).items()}
    users = {u.id: u for u in _just_joined(db, now)} | {uid: db.get(User, uid) for uid in known}
    found: dict[str, dict] = {}
    for uid, user in users.items():
        missing = without(db, user)
        if not missing:
            continue
        council = user.property.council
        gss, name = (council.gss_code, council.name) if council else ("unknown", "No council")
        job = found.setdefault(f"{KIND}:{gss}", {
            "title": f"{name}: no bin days for people who've just joined", "council": name, "who": [], "people": {}, "needs": "claude",
            "lines": ["The council has given us nothing for their homes, so another way has to be found."]})
        job["who"].append(f"{jobs.who(user)} · {missing}")
        job["people"][uid] = {"seen": now.isoformat(), **known.get(uid, {}), "who": job["who"][-1]}
    jobs.sync(db, KIND, found)


def _where(gss: str) -> str:
    page = BY_HAND.get(gss) or BLOCKED.get(gss)
    return f"To look by hand: <{page}|the council's own page>." if page else ""


def _tell(db: Session, r: ChangeLog, now: datetime) -> None:
    """Tag Adnan about whoever he hasn't heard of, the first time in a post and after that in its thread."""
    from app.services import inbox

    s, d = get_settings(), r.diff
    new = [uid for uid, p in d["people"].items() if not p.get("told") and now - datetime.fromisoformat(p["seen"]) >= SETTLE]
    if not new or not s.slack_alerts_channel:
        return
    search = s.claude_fire_url and s.claude_fire_token and _due(r, now)
    text = "\n".join(x for x in (
        f"*{d['council']}: {jobs._n(len(new), 'person has', 'people have')} just joined and the council has given us no bin days* {s.slack_alert_mention}".rstrip(),
        *(f"• {d['people'][uid]['who']}" for uid in new), _where(r.scope_id.split(":", 1)[1]),
        "_Claude will look for another way, and write what it finds in this thread._" if search else "") if x)
    where = {"channel": d["channel"], "thread_ts": d["ts"], "reply_broadcast": True} if d.get("ts") else {"channel": s.slack_alerts_channel}
    said = inbox._api("chat.postMessage", text=text, unfurl_links=False, **where)
    if not said.get("ok"):
        return
    more = {}
    if not d.get("ts"):
        more = {"channel": said["channel"], "ts": said["ts"],
                "link": inbox._get("chat.getPermalink", channel=said["channel"], message_ts=said["ts"]).get("permalink", "")}
    r.diff = {**d, **more, "people": {uid: {**p, "told": now.isoformat()} if uid in new else p for uid, p in d["people"].items()}}
    db.commit()


def _due(r: ChangeLog, now: datetime) -> bool:
    """Has this council gone unsearched since somebody last joined it, for a day?"""
    at = r.diff.get("searched")
    return not at or (now - datetime.fromisoformat(at) >= SEARCH_AGAIN and any(p["seen"] > at for p in r.diff["people"].values()))


def _search(db: Session, now: datetime) -> None:
    """Start Claude, for every council that's waiting for it in one go."""
    rows = jobs.open_jobs(db, KIND)
    due = [r for r in rows if r.diff.get("ts") and _due(r, now)]
    last = max((at for r in rows for at in (r.diff.get("searched"),) if at), default=None)
    tried = max((at for r in due for at in (r.diff.get("tried"),) if at), default=None)
    if not due or not jobs.can_wake(now) or (last and now - datetime.fromisoformat(last) < BETWEEN) \
            or (tried and now - datetime.fromisoformat(tried) < jobs.WAKE_AGAIN):
        return
    woke = jobs.wake_claude(db, due, "No bin days", [f"{r.diff['council']} {r.diff.get('link', '')}".strip() for r in due])
    for r in due:
        r.diff = {**r.diff, **({"searched": now.isoformat(), "found": None} if woke else {"tried": now.isoformat()})}
    db.commit()


def _found(db: Session, r: ChangeLog, now: datetime) -> None:
    """Claude's posts in Slack go out under Adnan's name, which tells him nothing: so we tag him."""
    from app.services import inbox

    d = r.diff
    if not d.get("searched") or d.get("found") or now - datetime.fromisoformat(d["searched"]) > READ_FOR:
        return
    # float: Slack's timestamps are seconds, and an earlier search's finding is still in the thread
    since = datetime.fromisoformat(d["searched"]).timestamp()
    said = inbox._get("conversations.replies", channel=d["channel"], ts=d["ts"], limit=100).get("messages") or []
    if not any(float(m["ts"]) > since and not inbox.ours(m) and FOR_ADNAN.match(m.get("text") or "") for m in said):
        return
    if inbox._api("chat.postMessage", channel=d["channel"], thread_ts=d["ts"], reply_broadcast=True, unfurl_links=False,
                  text=f"*{d['council']}: Claude has looked, and there's something for you here* {get_settings().slack_alert_mention}".rstrip()).get("ok"):
        r.diff = {**d, "found": now.isoformat()}
        db.commit()


def watch(db: Session, now: datetime | None = None) -> int:
    """The worker, every minute. Returns how many people are without days. At night it's only noted: Adnan
    is tagged and Claude started from seven."""
    from app.services import inbox

    now = now or jobs._now()
    _sync(db, now)
    if inbox.enabled() and 7 <= jobs._london(now).hour < 22:
        for r in jobs.open_jobs(db, KIND):
            _tell(db, r, now)
        _search(db, now)
        for r in jobs.open_jobs(db, KIND):
            _found(db, r, now)
    return len(people(db))
