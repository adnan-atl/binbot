"""How Binjamin is growing, worked out again by itself: where joiners come from, where people drop
out, which places are clumping and which have gone quiet, who passes it on, and what looks worth
improving, each with the numbers behind it.

Read it two ways:
- the private page at /check/<token> (app/tools/growth.py prints its address), for a person
- `python -m app.tools.ops growth`, a page of text, for whoever writes the suggestions
  (.claude/skills/growth-read)

It only reads. Joiners come from our database, visits and steps from PostHog, matched by the random
user id. Nothing here points at anyone: councils, postcode districts with a clump of five or more, and
counts. A home page test isn't told apart: both pages count as binjamin.uk.

The suggestions come from rules fixed here, so a quiet week can't be talked up. A gap is only called
one when it's bigger than chance would explain.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import logging
import math
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import session_factory
from app.services import connections
from app.services.connections import UK, Resident

log = logging.getLogger(__name__)

DAYS = 14          # how far back it looks
WEEK = timedelta(days=7)
CACHE_SECONDS = 600
PLACE_KM = 3.0     # a village and the next one: about as far as one local group reaches
SETTLED = timedelta(hours=48)  # by then a place has nearly always gone quiet
SHARE_WITHIN = timedelta(hours=72)
ENOUGH = 30        # people before a rate is worth comparing
COUNCIL_ENOUGH = 5
COUNCIL_SURE = .01  # stricter than one in twenty: dozens of councils are looked at, and a few would look bad by luck
STEPS = ("Opened the site", "Gave a postcode", "Said their bin days are right", "Gave a number", "Switched on")
FACEBOOK, EMAIL, SEARCH, LINKEDIN = "Facebook", "Email", "Search", "LinkedIn"
INVITE, WA_LINK, DIRECT, UNKNOWN = "Invite link", "WhatsApp link", "Typed in or a chat", "Not known"
_HOME = {"", "GB", "IM", "JE", "GG"}  # nearly every visit from elsewhere is a scanner

_lock = threading.Lock()
_found: tuple[float, Found] | None = None


def token() -> str | None:
    """None without a server key: a public one could be worked out."""
    key = get_settings().turnstile_secret
    return hmac.new(f"growth:{key}".encode(), b"page", hashlib.sha256).hexdigest()[:32] if key else None


# ---- reading ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Visitor:
    user: str       # our user id once they switched on, else ""
    at: datetime
    source: str
    campaign: str   # the utm_campaign on a tagged link: one per post
    app: str        # Facebook's own browser, or everything else
    council: str
    steps: int      # how many of STEPS they reached


def source_of(domain: str, browser: str, utm: str, clicked_fb: bool, invited: bool) -> str:
    """Where a visit came from. A tagged link says so itself; after that, the page they came from."""
    d, u = domain.lower(), utm.lower()
    if invited:
        return INVITE
    if u == "customerio" or "customeriomail" in d or "android.gm" in d or d.startswith("mail."):
        return EMAIL
    if u in ("facebook", "fb") or "facebook" in d or "facebook" in browser.lower() or clicked_fb:
        return FACEBOOK
    if u == "linkedin" or "linkedin" in d:
        return LINKEDIN
    if u:
        return utm[:30].capitalize()
    if d == "l.wl.co":
        return WA_LINK
    if any(s in d for s in ("google.", "bing.", "duckduckgo", "yahoo", "ecosia")):
        return SEARCH
    return DIRECT


def visitors(start: datetime, end: datetime) -> list[Visitor] | None:
    """One row a person since `start`, from PostHog. None if it can't be read."""
    from app.services.daily_report import _hogql, _ts

    s = get_settings()
    if not (s.posthog_personal_api_key and s.posthog_project_id):
        return None
    utc = lambda t: f"toDateTime('{_ts(t.astimezone(UTC))}', 'UTC')"
    first = lambda p: f"argMinIf(ifNull(toString(properties.{p}), ''), timestamp, event = '$pageview')"
    did = lambda e: f"countIf(event = '{e}') > 0"
    try:
        rows = _hogql(
            "SELECT ifNull(anyIf(distinct_id, event = 'reminders_switched_on'), ''), toUnixTimestamp(min(timestamp)), "
            f"{first('$referring_domain')}, {first('$browser')}, {first('utm_source')}, {first('utm_campaign')}, "
            "argMinIf(notEmpty(ifNull(toString(properties.fbclid), '')), timestamp, event = '$pageview'), "
            "argMinIf(properties.$current_url LIKE '%ref=%', timestamp, event = '$pageview'), "
            f"{first('$geoip_country_code')}, "
            "ifNull(toString(anyIf(properties.council, event = 'postcode_looked_up')), ''), "
            f"{did('postcode_looked_up')}, {did('calendar_confirmed')}, {did('phone_added')}, {did('reminders_switched_on')} "
            f"FROM events WHERE timestamp >= {utc(start)} AND timestamp < {utc(end)} "
            "AND NOT ifNull(properties.$pathname, '') LIKE '/d/%' "
            "GROUP BY person_id HAVING countIf(event = '$pageview') > 0 ORDER BY min(timestamp) LIMIT 50000")
    except Exception:
        log.warning("growth: PostHog couldn't be read", exc_info=True)
        return None
    out = []
    for user, at, domain, browser, utm, campaign, fb, ref, country, council, *did_it in rows:
        steps = max((i + 2 for i, x in enumerate(did_it) if x), default=1)  # a later step means the ones before it
        if steps == 1 and (country or "") not in _HOME:
            continue
        out.append(Visitor((user or "") if did_it[-1] else "", datetime.fromtimestamp(at, UTC),
                           source_of(domain or "", browser or "", utm or "", bool(fb), bool(ref)),
                           (campaign or "")[:40], "Facebook's browser" if "facebook" in (browser or "").lower() else "Other browsers",
                           council or "", steps))
    return out


# ---- working it out ------------------------------------------------------------------------------

@dataclass
class Idea:
    """Something to improve. `gain` is a rough count of extra joiners a week, for putting them in order."""
    title: str
    why: str
    gain: float = 0


@dataclass
class Place:
    name: str
    size: int
    sources: Counter
    first: datetime
    last: datetime
    today: int  # joined in the last 24 hours


@dataclass
class Found:
    now: datetime
    active: int
    days: list[tuple[str, Counter]]
    funnel: dict[str, list[int]]          # source: people at each step, last 7 days
    before: list[int]                     # everyone at each step, the 7 days before
    councils: dict[str, list[int]]        # gave a postcode, joined
    posts: dict[str, list[int]]           # campaign: visits, joined
    apps: dict[str, list[int]]            # browser: gave a number, joined
    places: list[Place]
    settled: list[int]                    # how big each Facebook place got, once settled
    late: int                             # how many joined those places after that
    shared: dict[str, list[int]]          # source: people with time to share, brought someone, joins that made
    read: bool = True                     # PostHog answered
    ideas: list[Idea] = field(default_factory=list)

    @property
    def everyone(self) -> list[int]:
        return [sum(f[i] for f in self.funnel.values()) for i in range(len(STEPS))]


def _apart(a_on: int, a: int, b_on: int, b: int) -> bool:
    from app.services.daily_report import _differ
    return bool(a and b) and _differ(a_on, a, b_on, b)


def _fluke(on: int, n: int, rate: float) -> float:
    """How often chance alone would give `on` or fewer out of `n`. Exact, so it holds for a handful."""
    return sum(math.comb(n, k) * rate ** k * (1 - rate) ** (n - k) for k in range(on + 1))


def look(people: list[Resident], seen: list[Visitor] | None, now: datetime) -> Found:
    visits = seen or []
    came = {v.user: v for v in visits if v.user}
    since, week = now - timedelta(days=DAYS), now - WEEK

    def source(r: Resident) -> str:
        return INVITE if r.by else came[r.id].source if r.id in came else UNKNOWN

    new = [r for r in people if r.on and since <= r.joined < now]
    whence = {r.id: source(r) for r in new}

    today = now.astimezone(UK).date()
    by_day: dict = {today - timedelta(days=i): Counter() for i in range(DAYS - 1, -1, -1)}
    for r in new:
        day = r.joined.astimezone(UK).date()
        if day in by_day:
            by_day[day][whence[r.id]] += 1

    funnel: dict[str, list[int]] = {}
    before = [0] * len(STEPS)
    councils: dict[str, list[int]] = {}
    posts: dict[str, list[int]] = {}
    apps: dict[str, list[int]] = {}
    for v in visits:
        rows = [before] if v.at < week else [funnel.setdefault(v.source, [0] * len(STEPS))]
        for row in rows:
            for i in range(v.steps):
                row[i] += 1
        if v.at < week:
            continue
        on = v.steps == len(STEPS)
        if v.council:
            c = councils.setdefault(v.council, [0, 0])
            c[0] += 1
            c[1] += on
        if v.campaign:
            p = posts.setdefault(f"{v.source}: {v.campaign}", [0, 0])
            p[0] += 1
            p[1] += on
        if v.steps >= 4:
            a = apps.setdefault(v.app, [0, 0])
            a[0] += 1
            a[1] += on

    places = [Place(connections.place(g), len(g), Counter(whence[r.id] for r in g), min(r.joined for r in g),
                    max(r.joined for r in g), sum(r.joined > now - connections.DAY for r in g))
              for g in connections.hotspots(new, PLACE_KM)]
    settled, late = [], 0
    for g in connections.hotspots([r for r in new if whence[r.id] == FACEBOOK], PLACE_KM, 1):
        began = min(r.joined for r in g)
        if now - began >= SETTLED:
            inside = sum(r.joined - began <= SETTLED for r in g)
            settled.append(inside)
            late += len(g) - inside

    kids: dict[str, list[Resident]] = {}
    for r in people:
        if r.by:
            kids.setdefault(r.by, []).append(r)
    shared: dict[str, list[int]] = {}
    for r in new:
        if now - r.joined < SHARE_WITHIN:
            continue
        brought = sum(timedelta(0) <= k.joined - r.joined <= SHARE_WITHIN for k in kids.get(r.id, ()))
        row = shared.setdefault(whence[r.id], [0, 0, 0])
        row[0] += 1
        row[1] += brought > 0
        row[2] += brought

    f = Found(now, sum(r.on for r in people), [(d.strftime("%a %-d %b"), c) for d, c in by_day.items()], funnel, before,
              councils, posts, apps, places, sorted(settled, reverse=True), late, shared, seen is not None)
    f.ideas = ideas(f)
    return f


def ideas(f: Found) -> list[Idea]:
    """What looks worth improving, most joiners first. Each rule needs enough people to go on."""
    out = []
    all_ = f.everyone

    worst = []
    for name, (n, on) in f.councils.items():
        rest_n, rest_on = all_[1] - n, all_[4] - on
        if n >= COUNCIL_ENOUGH and rest_n >= ENOUGH and _fluke(on, n, rest_on / rest_n) < COUNCIL_SURE:
            worst.append((n * rest_on / rest_n - on, name, n, on))
    if worst:
        worst.sort(reverse=True)
        lost = ", ".join(f"{name} ({on} of {n})" for _, name, n, on in worst)
        bad_n, bad_on = sum(w[2] for w in worst), sum(w[3] for w in worst)
        out.append(Idea("Mend or work around these councils, and don't promote there until then",
                        f"Joined after giving a postcode: {lost}. Everywhere else it's "
                        f"{all_[4] - bad_on} of {all_[1] - bad_n}.", sum(w[0] for w in worst)))

    if all_[0] >= ENOUGH:
        gains = [((all_[i] - all_[i + 1]) * .1 * (all_[4] / all_[i + 1]), i) for i in range(4) if all_[i + 1]]
        if gains:
            gain, i = max(gains)
            lost = lambda s: f.funnel[s][i] - f.funnel[s][i + 1]
            where = max(f.funnel, key=lost)
            out.append(Idea(f"Work on the step after “{STEPS[i].lower()}”",
                            f"{all_[i]} got that far and {all_[i] - all_[i + 1]} went no further, the step where most joiners are lost. "
                            f"Most of them came from {where} ({lost(where)}). "
                            f"Losing one in ten fewer would bring about {gain:.0f} more a week.", gain))

    fb, other = f.apps.get("Facebook's browser", [0, 0]), f.apps.get("Other browsers", [0, 0])
    if min(fb[0], other[0]) >= ENOUGH and _apart(fb[1], fb[0], other[1], other[0]):
        low, high, name = (fb, other, "Facebook's browser") if fb[1] / fb[0] < other[1] / other[0] else (other, fb, "other browsers")
        out.append(Idea(f"Check the last step in {name}",
                        f"After giving a number, {low[1]} of {low[0]} switched on there, against {high[1]} of {high[0]} elsewhere.",
                        low[0] * high[1] / high[0] - low[1]))

    fb_visits = f.funnel.get(FACEBOOK, [0])[0]
    tagged = sum(v[0] for k, v in f.posts.items() if k.startswith(FACEBOOK))
    if fb_visits >= ENOUGH and tagged < fb_visits / 2:
        out.append(Idea("Give each Facebook post its own link",
                        f"{fb_visits - tagged} of {fb_visits} Facebook visits can't be put down to a post, so we can't tell which "
                        "groups work. Add ?utm_source=facebook&utm_campaign=place-name to the address."))
    judged = {k: v for k, v in f.posts.items() if v[0] >= ENOUGH}
    if len(judged) > 1:
        rate = lambda k: judged[k][1] / judged[k][0]
        best, last = max(judged, key=rate), min(judged, key=rate)
        if _apart(*reversed(judged[best]), *reversed(judged[last])):
            out.append(Idea("Do more like the best post",
                            f"{best}: {judged[best][1]} of {judged[best][0]} visits joined. {last}: {judged[last][1]} of {judged[last][0]}."))

    if len(f.settled) >= 10:
        one = sum(n == 1 for n in f.settled)
        out.append(Idea("Reach new places before going back to old ones" if f.late < len(f.settled) / 4
                        else "Go back to places that are still growing",
                        f"{len(f.settled)} Facebook places are over two days old: they brought {sum(f.settled) / len(f.settled):.1f} people each, "
                        f"{one} stopped at one, and {f.late} more joined later."))

    if sum(s[0] for s in f.shared.values()) >= ENOUGH:
        n, did, joins = (sum(s[i] for s in f.shared.values()) for i in range(3))
        why = f"{did} of {n} people brought someone by link within three days of joining, {joins} joins in all."
        big = {k: v for k, v in f.shared.items() if v[0] >= ENOUGH and k not in (UNKNOWN,)}
        if len(big) > 1:
            rate = lambda k: big[k][1] / big[k][0]
            best, last = max(big, key=rate), min(big, key=rate)
            if _apart(big[best][1], big[best][0], big[last][1], big[last][0]):
                why += f" {best}: {big[best][1]} of {big[best][0]}. {last}: {big[last][1]} of {big[last][0]}."
        out.append(Idea("Try one change to how people are asked to share", why, n * .01 * joins / did if did else 0))
    return sorted(out, key=lambda i: -i.gain)


def latest() -> Found:
    """At most CACHE_SECONDS old, however many people have the page open."""
    global _found
    with _lock:
        if _found and time.monotonic() - _found[0] < CACHE_SECONDS:
            return _found[1]
        db = session_factory()()
        try:
            got = work_out(db, datetime.now(UTC))
        finally:
            db.close()
        if got.read:  # a failed read is tried again next time
            _found = (time.monotonic(), got)
        return got


def work_out(db: Session, now: datetime) -> Found:
    return look(connections.residents(db), visitors(now - timedelta(days=DAYS), now), now)


# ---- saying it -----------------------------------------------------------------------------------

def _pct(a: int, b: int) -> str:
    return f"{100 * a / b:.0f}%" if b else "–"


def _sources(f: Found) -> list[str]:
    total: Counter = Counter()
    for _, c in f.days:
        total.update(c)
    return [s for s, _ in total.most_common()]


def _state(p: Place, now: datetime) -> str:
    return "new" if now - p.first < connections.DAY else f"{p.today} in the last day" if p.today else "quiet"


def text(f: Found) -> list[str]:
    """Everything on the page, as lines short enough to read in one go."""
    at = f.now.astimezone(UK).strftime("%H:%M on %a %-d %b")
    if not f.read:
        return [f"Growth at {at}: {f.active} residents. PostHog couldn't be read, so nothing about where they came from."]
    split = lambda c: ", ".join(f"{s} {n}" for s, n in c.most_common()) or "nobody"
    out = [f"Growth at {at}: {f.active} residents.", "", "Joined, by where they came from:"]
    out += [f"  {d}: {sum(c.values())} ({split(c)})" for d, c in f.days if c]
    out += ["", "Last 7 days, people at each step (" + " > ".join(STEPS) + "):"]
    for s, row in sorted(f.funnel.items(), key=lambda kv: -kv[1][0]):
        out.append(f"  {s}: {' > '.join(map(str, row))} ({_pct(row[4], row[0])})")
    out.append(f"  Everyone: {' > '.join(map(str, f.everyone))} ({_pct(f.everyone[4], f.everyone[0])}). "
               f"The 7 days before: {' > '.join(map(str, f.before))} ({_pct(f.before[4], f.before[0])})")
    if f.posts:
        out += ["", "Tagged links, visits and joined:"]
        out += [f"  {k}: {n}, {on}" for k, (n, on) in sorted(f.posts.items(), key=lambda kv: -kv[1][0])[:20]]
    out += ["", f"Places with {connections.HOTSPOT} or more joiners in {DAYS} days, each within {PLACE_KM:.0f} km of another:"]
    out += [f"  {p.name}: {p.size}, {_state(p, f.now)} ({split(p.sources)})" for p in f.places] or ["  none"]
    out += ["", "Brought someone by link within 3 days of joining:"]
    out += [f"  {s}: {did} of {n}, {joins} joins" for s, (n, did, joins) in sorted(f.shared.items(), key=lambda kv: -kv[1][0])] or ["  too soon"]
    out += ["", "Worth improving, by the rules in services/growth.py:"]
    out += [f"  {i + 1}. {x.title}. {x.why}" + (f" Worth about {x.gain:.0f} a week." if x.gain >= 1 else "")
            for i, x in enumerate(f.ideas)] or ["  nothing with enough people behind it yet"]
    return out


def page() -> str:
    f = latest()
    e = html.escape
    at = f.now.astimezone(UK).strftime("%H:%M on %-d %B")
    if not f.read:
        body = "<p class=v>The visit numbers can't be read just now. This page tries again in ten minutes.</p>"
    else:
        rank = _sources(f)
        shown = rank[:3]
        shade = lambda s: shown.index(s) if s in shown else 3
        most = max((sum(c.values()) for _, c in f.days), default=0) or 1

        def bar(c: Counter, of: int) -> str:
            parts = [0] * 4
            for s, n in c.items():
                parts[shade(s)] += n
            return "<span class=bar>" + "".join(f'<i class=s{i} style="width:{100 * n / of:.1f}%"></i>' for i, n in enumerate(parts) if n) + "</span>"

        key = "".join(f"<span><i class=s{i}></i>{e(s)}</span>" for i, s in enumerate(shown + (["Everything else"] if len(rank) > 3 else [])))
        rows = "".join(f"<div class=row><span>{e(d)}</span>{bar(c, most)}<b>{sum(c.values())}</b></div>" for d, c in f.days)
        ideas_ = "".join(f"<li><b>{e(i.title)}</b><br>{e(i.why)}</li>" for i in f.ideas) or "<li>Nothing with enough people behind it yet.</li>"
        a = f.everyone
        steps = "".join(f"<div class=row><span>{e(s)}</span><span class=bar><i class=s0 style='width:{100 * n / (a[0] or 1):.1f}%'></i></span>"
                        f"<b>{n}</b></div>" for s, n in zip(STEPS, a))
        table = lambda head, lines: ("<div class=scroll><table><tr>" + "".join(f"<th>{e(h)}</th>" for h in head) + "</tr>"
                                     + "".join("<tr>" + "".join(f"<td>{e(str(x))}</td>" for x in r) + "</tr>" for r in lines) + "</table></div>")
        by_source = table(("Came from", "Visits", "Joined", ""), [(s, r[0], r[4], _pct(r[4], r[0])) for s, r in
                                                                 sorted(f.funnel.items(), key=lambda kv: -kv[1][0])])
        big = max((p.size for p in f.places), default=1)
        spots = "".join(f"<div class=row><span>{e(p.name)}<small>{e(_state(p, f.now))}</small></span>{bar(p.sources, big)}<b>{p.size}</b></div>"
                        for p in f.places) or "<p>None yet.</p>"
        posts = ("<h2>Which posts work</h2>" + table(("Link", "Visits", "Joined", ""), [
            (k, n, on, _pct(on, n)) for k, (n, on) in sorted(f.posts.items(), key=lambda kv: -kv[1][0])[:20]])) if f.posts else ""
        passed = table(("Came from", "People", "Brought someone", "Joins"), [
            (s, *r) for s, r in sorted(f.shared.items(), key=lambda kv: -kv[1][0])]) if f.shared else "<p>Too soon to say.</p>"
        body = (f"<h2>Worth improving</h2><p>Biggest gain first, from the last 7 days.</p><ol>{ideas_}</ol>"
                f"<h2>Who joined, and from where</h2><div class=key>{key}</div>{rows}"
                f"<h2>Where people drop out</h2><p>The last 7 days. {_pct(a[4], a[0])} of visitors joined"
                f"{f', against {_pct(f.before[4], f.before[0])} the 7 days before' if f.before[0] else ''}.</p>{steps}{by_source}"
                f"<h2>Places taking off</h2><p>Five or more joiners in the last {DAYS} days, each within {PLACE_KM:.0f} km of another.</p>"
                f"<div class=key>{key}</div>{spots}{posts}"
                f"<h2>Who passes it on</h2><p>People who brought someone by link within three days of joining.</p>{passed}")
    return f"""<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="600">
<title>How we're growing</title><style>
:root{{color-scheme:light dark;--bg:#fff;--ink:#302323;--soft:#6e6363;--line:#e6e1d7;--s0:#257de0;--s1:#f47230;--s2:#00b894;--s3:#b3a9a0}}
@media(prefers-color-scheme:dark){{:root{{--bg:#1c1616;--ink:#f4efe8;--soft:#b8adab;--line:#453a3a;--s0:#338ced;--s1:#e76624;--s2:#00a888;--s3:#75696a}}}}
*{{box-sizing:border-box}}body{{margin:0 auto;max-width:720px;padding:32px 20px 60px;font:16px/1.5 system-ui,-apple-system,sans-serif;color:var(--ink);background:var(--bg)}}
h1{{font-size:28px;line-height:1.2;margin:0 0 6px}}h2{{font-size:20px;margin:40px 0 6px}}p{{margin:0 0 14px}}.v{{font-size:20px;font-weight:600;margin:20px 0}}
ol{{padding-left:22px;margin:0}}li{{margin-bottom:14px;overflow-wrap:anywhere}}small{{display:block;color:var(--soft);font-size:14px}}.scroll{{overflow-x:auto}}
.row{{display:grid;grid-template-columns:minmax(0,38%) minmax(0,1fr) 40px;gap:12px;align-items:center;margin:8px 0;line-height:1.3}}.row b{{text-align:right}}
.bar{{display:flex;gap:2px;height:20px}}.bar i{{border-radius:3px}}.s0{{background:var(--s0)}}.s1{{background:var(--s1)}}.s2{{background:var(--s2)}}.s3{{background:var(--s3)}}
.key{{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:14px;margin-bottom:8px}}.key i{{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:6px}}
table{{width:100%;border-collapse:collapse;margin:14px 0;font-variant-numeric:tabular-nums}}th,td{{text-align:right;padding:9px 0 9px 12px;border-bottom:1px solid var(--line)}}
th{{font-weight:500;color:var(--soft);font-size:14px}}th:first-child,td:first-child{{text-align:left;padding-left:0}}
</style></head><body><h1>How we're growing</h1><p>{f.active} residents. Worked out at {at}, and again every ten minutes while it's open.</p>{body}</body></html>"""
