"""Two home pages side by side for a day or so: half of new visitors get og, the rest oat.

Off until someone starts it on the server (app/tools/homepage_test.py), and over by itself at the
time it was given. Whoever has been on the site before stays on oat and out of the count: that's
judged by address, from the server's own logs, because the site puts nothing on anyone's device.

- Which page: worked out from the address each time, so somebody who comes back gets the same one.
- What's kept: one-way codes of the addresses seen before the start, never an address. Deleted when
  the test ends.
- The numbers: a private page at /check/<token>, never Slack. The token comes from a key on the server.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import session_factory
from app.models import Asset

log = logging.getLogger(__name__)

NAME = "homepage_test"
TRY, USUAL = "og", "oat"  # the page being tried, and the one it's up against
CACHE_SECONDS = 30
AGAIN_SECONDS = 600  # the same kind of device back within this is the same visit
ENOUGH = 200  # visits to each page before a winner is called
STEPS = ("visits", "postcode", "days", "number", "on")

# Search engines, link previews and scripts always get the usual page and aren't counted.
_NOT_PEOPLE = re.compile(r"bot|crawl|spider|slurp|preview|facebookexternalhit|WhatsApp/|curl|wget|python|"
                         r"httpx|headless|monitor|uptime|lighthouse", re.I)

_lock = threading.Lock()
_state: tuple[float, dict | None] | None = None
_numbers: tuple[float, dict | None] | None = None


def _secret() -> str:
    return get_settings().turnstile_secret


def _code(purpose: str, text: str) -> str:
    return hmac.new(f"homepage-test:{purpose}:{_secret()}".encode(), text.encode(), hashlib.sha256).hexdigest()


def _home(ip: str) -> str | None:
    """One household's address. On IPv6 that's the first half: phones change the rest all day."""
    try:
        a = ipaddress.ip_address(ip.strip("[] "))
    except ValueError:
        return None
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return str(a) if a.version == 4 else str(ipaddress.ip_network((a, 64), strict=False))


def known_code(ip: str) -> str | None:
    home = _home(ip)
    return _code("known", home)[:16] if home else None


def token() -> str | None:
    """The private page's address. None without a server key: a public one could be worked out."""
    return _code("page", "results")[:32] if _secret() else None


# ---- starting and stopping ----------------------------------------------------------------------

def forget_cached() -> None:
    global _state, _numbers
    with _lock:
        _state = _numbers = None


def _read(db: Session) -> dict | None:
    row = db.get(Asset, NAME)
    return json.loads(row.data) if row is not None else None


def _write(db: Session, state: dict) -> None:
    row = db.get(Asset, NAME) or Asset(name=NAME)
    row.data, row.updated_at = json.dumps(state).encode(), datetime.now(timezone.utc)
    db.add(row)
    db.commit()
    forget_cached()


def addresses_in(logs: str) -> set[str]:
    """Visitors' addresses in the api's and Caddy's logs. WhatsApp's calls and health checks aren't visits."""
    out = set()
    for line in logs.splitlines():
        if '"remote_ip"' in line:
            m = re.search(r'"remote_ip":\s*"([^"]+)"', line)
        elif "/webhooks" in line or "/api/health" in line:
            continue
        else:
            m = re.search(r'([0-9a-fA-F.:]+):\d+ - "(?:GET|POST|PUT|HEAD) /', line)
        if m and _home(m.group(1)):
            out.add(m.group(1))
    return out


def running(db: Session) -> bool:
    state = _read(db)
    return bool(state) and datetime.now(timezone.utc) < datetime.fromisoformat(state["until"])


def start(db: Session, logs: str, until: datetime) -> dict:
    """Begin, leaving alone everyone in `logs`. Run again while it's on, it only moves the end."""
    state = _read(db)
    if running(db):
        state["until"] = until.isoformat()
    else:
        state = {"start": datetime.now(timezone.utc).isoformat(), "until": until.isoformat(),
                 "known": sorted({c for c in map(known_code, addresses_in(logs)) if c})}
    _write(db, state)
    return state


def stop(db: Session) -> None:
    state = _read(db)
    if state:
        _write(db, {**state, "until": min(datetime.now(timezone.utc), datetime.fromisoformat(state["until"])).isoformat(),
                    "known": []})


def current() -> dict | None:
    """The test as last read, at most CACHE_SECONDS old. Drops the address codes once it's over."""
    global _state
    with _lock:
        hit = _state
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    db = session_factory()()
    try:
        state = _read(db)
        if state and state["known"] and datetime.now(timezone.utc) >= datetime.fromisoformat(state["until"]):
            state["known"] = []
            _write(db, state)
    finally:
        db.close()
    if state:
        state = {"start": datetime.fromisoformat(state["start"]), "until": datetime.fromisoformat(state["until"]),
                 "known": frozenset(state["known"])}
    with _lock:
        _state = (time.monotonic(), state)
    return state


# ---- which page ---------------------------------------------------------------------------------

def page_for(ip: str, agent: str, ours: bool = False) -> str | None:
    """og or oat for somebody in the test, None for everyone else: they get the usual page. Any
    trouble means the usual page."""
    try:
        t = current()
        if not t or not t["start"] <= datetime.now(timezone.utc) < t["until"]:
            return None
        home = _home(ip)
        if ours or home is None or not agent or _NOT_PEOPLE.search(agent) or known_code(ip) in t["known"]:
            return None
        return TRY if int(_code("half", home)[:8], 16) % 2 else USUAL
    except Exception:
        log.warning("home page test: showing the usual page", exc_info=True)
        return None


# ---- the numbers --------------------------------------------------------------------------------

def _count(rows: list, out: dict, until: float) -> dict:
    """Adds real people's visits to `out`. Two things that say nothing about a page are taken out, the
    same way for both: visits from outside the UK, nearly all of them scanners dressed as browsers, and
    the same kind of device opening the same page again within AGAIN_SECONDS, which is one visit."""
    left = {"left_out": 0, "abroad": 0, "again": 0}
    latest: dict[tuple, tuple[float, list]] = {}  # (page, device) -> when last seen, what's been counted
    for page, at, zone, device, invited, *reached in rows:
        if page not in out:
            left["left_out"] += at < until
            continue
        if zone != "Europe/London":
            left["abroad"] += 1
            continue
        last, seen = latest.get((page, device), (0, None))
        if seen is None or at - last > AGAIN_SECONDS:
            seen = [False] * 4 + [bool(invited)]
        else:
            left["again"] += 1
        latest[(page, device)] = (at, seen)
        for k, (step, got) in enumerate(zip(STEPS, (True, *reached))):
            if got and not seen[k]:
                seen[k] = True
                out[page][step][0] += 1
                out[page][step][1] += not seen[4]
    return left


def numbers(t: dict) -> dict | None:
    """{page: {step: [everyone, without invite links]}} plus the visits not counted and why, from PostHog; None if it can't be read."""
    from app.services.daily_report import _hogql, _ts

    span = (f"timestamp >= toDateTime('{_ts(t['start'].astimezone(timezone.utc))}', 'UTC') "
            f"AND timestamp < toDateTime('{_ts((t['until'] + timedelta(days=1)).astimezone(timezone.utc))}', 'UTC')")
    out: dict = {p: {s: [0, 0] for s in STEPS} for p in (TRY, USUAL)}
    device = ", ' ', ".join(f"ifNull(toString(any(properties.{p})), '')" for p in (
        "$os", "$os_version", "$browser", "$browser_version", "$screen_width", "$screen_height", "$browser_language"))
    try:
        # One row a visit. HogQL stops at 100 rows unless told otherwise.
        rows = _hogql(
            "SELECT ifNull(toString(any(properties.home_test)), ''), toUnixTimestamp(min(timestamp)), "
            f"ifNull(toString(any(properties.$timezone)), ''), concat({device}), "
            "countIf(event = '$pageview' AND properties.$current_url LIKE '%ref=%') > 0, "
            "countIf(event = 'screen_viewed' AND toString(properties.screen) = 'postcode') > 0, "
            "countIf(event = 'calendar_confirmed') > 0, countIf(event = 'phone_added') > 0 "
            f"FROM events WHERE properties.$lib = 'web' AND {span} GROUP BY properties.$session_id "
            "HAVING countIf(event = '$pageview') > 0 ORDER BY min(timestamp) LIMIT 50000")
        out.update(_count(rows, out, t["until"].timestamp()))
        mine = "toString(person.properties.signup_home_test)"
        for page, n, alone in _hogql(
                f"SELECT {mine}, uniq(person_id), uniqIf(person_id, toString(properties.referred) NOT IN ('true', '1')) "
                f"FROM events WHERE event = 'reminders_switched_on' AND {mine} IN ('{TRY}', '{USUAL}') AND {span} GROUP BY 1"):
            out[page]["on"] = [int(n), int(alone)]
    except Exception:
        log.warning("home page test: PostHog couldn't be read", exc_info=True)
        return None
    return out


def _cached_numbers(t: dict) -> dict | None:
    global _numbers
    with _lock:
        hit = _numbers
    if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
        return hit[1]
    got = numbers(t)
    with _lock:
        _numbers = (time.monotonic(), got)
    return got


def _between(on: int, n: int) -> tuple[float, float]:
    """Where the real rate probably is (95%, Wilson)."""
    if not n:
        return 0.0, 1.0
    p, z = min(on / n, 1.0), 1.96
    mid, d = p + z * z / (2 * n), 1 + z * z / n
    half = z * (p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5
    return max(0.0, (mid - half) / d), min(1.0, (mid + half) / d)


def verdict(n: dict) -> str:
    """Said by a rule fixed before the first visit, so the numbers can't talk anyone into it."""
    from app.services.daily_report import _differ

    (a, a_on), (b, b_on) = ((n[p]["visits"][0], n[p]["on"][0]) for p in (TRY, USUAL))
    if min(a, b) < ENOUGH:
        return f"Too early to call. It needs {ENOUGH} visits to each page: og has {a}, the current page {b}."
    if not _differ(a_on, a, b_on, b):
        return "No clear winner. The gap is small enough to be luck."
    return ("og converts better" if a_on / a > b_on / b else "The current page converts better") + ", by more than luck would explain."


def results_page() -> str | None:
    t = current()
    if not t or datetime.now(timezone.utc) > t["until"] + timedelta(days=1):
        return None
    n = _cached_numbers(t)
    uk = ZoneInfo("Europe/London")
    at = lambda d: d.astimezone(uk).strftime("%H:%M on %-d %B")
    over = datetime.now(timezone.utc) >= t["until"]
    when = f"Started {at(t['start'])}, {'ended' if over else 'ends by itself'} {at(t['until'])}."
    if n is None:
        body = "<p class=v>The numbers can't be read just now. This page tries again in a minute.</p>"
    else:
        names = {"visits": "Visits", "postcode": "Reached the postcode step", "days": "Said their bin days are right",
                 "number": "Gave their number", "on": "Switched on"}

        def cell(p: str, s: str, i: int) -> str:
            k, of = n[p][s][i], n[p]["visits"][i]
            return f"<td>{k}" + (f" <small>{100 * k / of:.0f}%</small>" if s != "visits" and of else "") + "</td>"

        def table(i: int) -> str:
            rows = "".join(f"<tr{' class=on' if s == 'on' else ''}><th>{names[s]}</th>{cell(TRY, s, i)}{cell(USUAL, s, i)}</tr>"
                           for s in STEPS)
            return f"<table><tr><th></th><th>og</th><th>Current page</th></tr>{rows}</table>"

        spread = " ".join("{}: between {:.0f}% and {:.0f}%.".format(
            name, *(100 * x for x in _between(n[p]["on"][0], n[p]["visits"][0])))
            for p, name in ((TRY, "og"), (USUAL, "Current page")) if n[p]["visits"][0])
        early = "" if over or verdict(n).startswith("Too early") else " That's so far: it can still change until the test ends."
        body = (f"<p class=v>{html.escape(verdict(n))}{html.escape(early)}</p>{table(0)}"
                f"<p>Where each page's real switch-on rate probably is. {spread or 'No visits yet.'}</p>"
                f"<h2>Without invite links</h2><p>A neighbour's invite converts better than any page, so here are the rest alone.</p>{table(1)}"
                f"<h2>Not counted</h2><p>{n['abroad']} visits from outside the UK, nearly all automatic scanners. {n['again']} repeats: "
                "the same kind of device opening the same page again within 10 minutes counts once. "
                f"{n['left_out']} from people who'd been here before, our own connections, or /d/og opened directly.</p>")
    return f"""<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="60">
<title>Which page converts better</title><style>
body{{margin:0 auto;max-width:620px;padding:32px 20px;font:16px/1.5 system-ui,-apple-system,sans-serif;color:#302323;background:#fff}}
h1{{font-size:26px;line-height:1.2;margin:0 0 6px}}h2{{font-size:19px;margin:36px 0 4px}}p{{margin:0 0 16px}}.v{{font-size:20px;font-weight:600;margin:20px 0}}
table{{width:100%;border-collapse:collapse;margin:0 0 16px;font-variant-numeric:tabular-nums}}
th,td{{text-align:right;padding:10px 0 10px 12px;border-bottom:1px solid #e6e1d7;font-weight:400}}td{{white-space:nowrap}}
th:first-child{{text-align:left;padding-left:0}}tr:first-child th,.on th,.on td{{font-weight:700}}small{{color:#6e6363;font-weight:400;font-size:14px}}
</style></head><body><h1>Which page converts better</h1><p>{when} Refreshes every minute.</p>{body}</body></html>"""
