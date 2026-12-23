"""Who brought whom, and where residents gather: a private page at /check/<token>, next to the home
page test's. The token comes from a key on the server (app/tools/connections.py prints the address).

The site is public and links get passed on, so nothing on the page points at anyone: no names,
streets, full postcodes or numbers, and every dot is moved to the middle of a square about 2 km wide.

A hotspot is five or more residents, each within a kilometre of another. It's worked out from where
people live, not from invite links, so it also shows places where word spread without one.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import math
import re
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.core.db import session_factory
from app.models import Council, Property, User, UserStatus
from app.services import uk_map

UK = ZoneInfo("Europe/London")
CACHE_SECONDS = 60
NEAR_KM = 1.0
KM_A_MILE = 1.609
HOTSPOT = 5
DAY = timedelta(hours=24)
LONDON = (51.27, -0.56, 51.70, 0.32)  # south, west, north, east: drawn again, larger

_lock = threading.Lock()
_page: tuple[float, str] | None = None


def token() -> str | None:
    """None without a server key: a public one could be worked out."""
    key = get_settings().turnstile_secret
    return hmac.new(f"connections:{key}".encode(), b"page", hashlib.sha256).hexdigest()[:32] if key else None


@dataclass(frozen=True)
class Resident:
    id: str
    by: str | None  # who brought them
    on: bool        # gets reminders now
    joined: datetime
    lat: float
    lng: float
    district: str   # "BN1", never the whole postcode
    council: str


def residents(db: Session) -> list[Resident]:
    """Everyone who gets reminders, and anyone who brought someone, even if they've since stopped."""
    brought = aliased(User)
    rows = db.execute(
        select(User.id, User.referred_by_id, User.status, func.coalesce(User.consent_at, User.created_at),
               Property.lat, Property.lng, Property.postcode, Council.name)
        .join(Property, User.property_id == Property.id)
        .outerjoin(Council, Property.council_id == Council.id)
        .where(func.coalesce(User.lookup_source, "") != "seed", Property.lat.is_not(None), Property.lng.is_not(None),
               or_(User.status == UserStatus.active,
                   select(brought.id).where(brought.referred_by_id == User.id).exists()))
        .order_by(User.created_at)).all()
    return [Resident(i, by, st == UserStatus.active, at if at.tzinfo else at.replace(tzinfo=UTC),
                     lat, lng, pc.split(" ")[0], council or "")
            for i, by, st, at, lat, lng, pc, council in rows]


def km(a: Resident, b: Resident) -> float:
    p, q = math.radians(a.lat), math.radians(b.lat)
    h = (math.sin((q - p) / 2) ** 2
         + math.cos(p) * math.cos(q) * math.sin(math.radians(b.lng - a.lng) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(h))


def hotspots(people: list[Resident]) -> list[list[Resident]]:
    """Groups of HOTSPOT or more where everyone is within NEAR_KM of someone else in it, biggest first."""
    squares: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, r in enumerate(people):  # squares at least 1 km each way, as far north as Shetland
        squares[(math.floor(r.lat * 100), math.floor(r.lng * 50))].append(i)
    seen, out = set(), []
    for i in range(len(people)):
        if i in seen:
            continue
        seen.add(i)
        group, look = [], [i]
        while look:
            k = look.pop()
            group.append(people[k])
            y, x = math.floor(people[k].lat * 100), math.floor(people[k].lng * 50)
            for j in (j for dy in (-1, 0, 1) for dx in (-1, 0, 1) for j in squares.get((y + dy, x + dx), ())):
                if j not in seen and km(people[k], people[j]) <= NEAR_KM:
                    seen.add(j)
                    look.append(j)
        if len(group) >= HOTSPOT:
            out.append(group)
    return sorted(out, key=lambda g: (-len(g), min(r.joined for r in g)))


def chains(people: list[Resident]) -> list[tuple[Resident, list[Resident]]]:
    """(who started it, everyone it reached), biggest first."""
    known = {r.id: r for r in people}
    kids: dict[str, list[Resident]] = defaultdict(list)
    for r in people:
        if r.by in known:
            kids[r.by].append(r)
    out = []
    for r in people:
        if r.by in known or r.id not in kids:
            continue
        reached, step, met = [], kids[r.id], {r.id}
        while step:
            met |= {k.id for k in step}
            reached += step
            step = [g for k in step for g in kids.get(k.id, ()) if g.id not in met]
        out.append((r, reached))
    return sorted(out, key=lambda c: -len(c[1]))


def place(group: list[Resident]) -> str:
    councils = Counter(r.council for r in group if r.council).most_common(1)
    districts = " and ".join(d for d, _ in Counter(r.district for r in group).most_common(2))
    return f"{districts}, {councils[0][0]}" if councils else districts


# ---- drawing ------------------------------------------------------------------------------------

def _dot(r: Resident) -> tuple[float, float]:
    """On the map, at the middle of a square about 2 km wide: never where they live."""
    return uk_map.project((math.floor(r.lng / 0.03) + 0.5) * 0.03, (math.floor(r.lat / 0.02) + 0.5) * 0.02)


def _map(outline: str, people: list[Resident], spots: list[list[Resident]], box: tuple[float, float, float, float],
         label: str, inset: bool) -> str:
    """One map. `box` is south, west, north, east. Sizes are set in the box's own units, so the big
    London map and the UK one look alike."""
    (x0, y1), (x1, y0) = uk_map.project(box[1], box[0]), uk_map.project(box[3], box[2])
    w, h = x1 - x0, y1 - y0
    u = w / 620  # one pixel at full width
    known = {r.id: r for r in people}
    lines = []
    for r in people:
        if r.by in known:
            (ax, ay), (bx, by) = _dot(known[r.by]), _dot(r)
            if (ax, ay) != (bx, by):  # a gentle bend, so two lines between the same places can be told apart
                cx, cy = (ax + bx) / 2 - (by - ay) * .15, (ay + by) / 2 + (bx - ax) * .15
                lines.append(f'<path d="M{ax:.1f} {ay:.1f}Q{cx:.1f} {cy:.1f} {bx:.1f} {by:.1f}"/>')
    dots: dict[tuple[float, float], list[bool]] = defaultdict(list)
    for r in people:
        if r.on:
            dots[_dot(r)].append(r.by is not None)
    marks = "".join(f'<circle class="{"l" if sum(v) * 2 > len(v) else "o"}" cx="{x:.1f}" cy="{y:.1f}" '
                    f'r="{(3.2 + 1.7 * math.sqrt(len(v) - 1)) * u:.2f}"/>' for (x, y), v in dots.items())
    rings, pins = "", []
    (lx0, ly1), (lx1, ly0) = uk_map.project(LONDON[1], LONDON[0]), uk_map.project(LONDON[3], LONDON[2])
    for n, g in enumerate(spots, 1):
        x, y = (sum(xy) / len(g) for xy in zip(*map(_dot, g)))  # from the moved dots: five people can share one home
        if not (x0 <= x <= x1 and y0 <= y <= y1) or (not inset and lx0 <= x <= lx1 and ly0 <= y <= ly1):
            continue
        rad = 15 * u
        ty = y - rad * 2.1
        while any(math.hypot(x - px, ty - py) < 2 * rad for px, py in pins):  # neighbours: a longer pin
            ty -= rad / 2
        pins.append((x, ty))
        rings += (f'<path class="s" d="M{x:.1f} {y:.1f}V{ty:.1f}"/><circle class="n" cx="{x:.1f}" cy="{ty:.1f}" r="{rad:.2f}"/>'
                  f'<text x="{x:.1f}" y="{ty + 6 * u:.2f}" font-size="{18 * u:.2f}">{n}</text>')
    if not inset:
        rings += (f'<rect class="b" x="{lx0:.1f}" y="{ly0:.1f}" width="{lx1 - lx0:.1f}" height="{ly1 - ly0:.1f}"/>'
                  f'<text class="t" x="{lx1 + 5 * u:.1f}" y="{ly1 + 14 * u:.1f}" font-size="{17 * u:.2f}">London</text>')
    return (f'<svg role="img" aria-label="{label}" viewBox="{x0:.1f} {y0:.1f} {w:.1f} {h:.1f}" '
            f'style="--u:{u:.3f}px{";--edge:#f3efe6" if inset else ""}">{outline}<g class="i">{"".join(lines)}</g>{marks}{rings}</svg>')


def _table(head: tuple[str, ...], rows: list[tuple]) -> str:
    cells = lambda row, tag: "".join(f"<{'th' if i == 0 else tag}>{html.escape(str(c))}</{'th' if i == 0 else tag}>"
                                     for i, c in enumerate(row))
    body = "".join(f"<tr>{cells(r, 'td')}</tr>" for r in rows)
    return f"<table><tr>{cells(head, 'th')}</tr>{body}</table>"


def _many(n: int, one: str, more: str) -> str:
    return f"{n:,} {one if n == 1 else more}"


def _miles(distance_km: float) -> str:
    n = round(distance_km / KM_A_MILE)
    return "Under a mile" if n < 1 else f"{n:,} {'mile' if n == 1 else 'miles'}"


def render(people: list[Resident], outline: str, now: datetime) -> str:
    on = [r for r in people if r.on]
    known = {r.id: r for r in people}
    spots, trees = hotspots(on), chains(people)
    invited = [r for r in on if r.by]
    new = lambda g: sum(r.joined > now - DAY for r in g)
    parts = [(f"<h1>Who brought whom</h1><p>As of {now.astimezone(UK).strftime('%H:%M on %-d %B')}. Refreshes every minute.</p>"
             f"<p class=v>{_many(len(on), 'resident', 'residents')}, {len(invited):,} through someone's link. "
             f"{_many(len(spots), 'hotspot', 'hotspots')}.</p>")]
    busy = max(spots, key=new, default=None)
    if busy and new(busy) >= 3:
        parts.append(f"<p><b>Growing now: {html.escape(place(busy))}.</b> {new(busy)} of its {len(busy)} residents "
                     "joined in the last 24 hours.</p>")
    if outline:
        parts.append(_map(f'<g class="c" id="uk">{outline}</g>', people, spots, (49.85, -8.2, 58.8, 1.9), "Residents and invites across the UK", False)
                     + '<p class=k><span><i class="l"></i>Mostly came through a link</span> <span><i class="o"></i>Mostly didn\'t</span> '
                       '<span><i class="n"></i>Hotspot</span> Bigger dots are more people, and lines join who brought whom.</p>'
                     + "<h2>London, closer</h2>" + _map('<use href="#uk"/>', people, spots, LONDON, "Residents and invites in London", True))
    if spots:
        parts.append("<h2>Hotspots</h2><p>Five or more residents, each within about half a mile of another. Where few came "
                     "through a link, people probably passed on the plain address, and we can't see who.</p>"
                     + _table(("", "Residents", "By link", "Last 24 hours"),
                              [(f"{n}. {place(g)}", len(g), sum(r.by is not None for r in g), new(g))
                               for n, g in enumerate(spots, 1)]))
    if trees:
        parts.append("<h2>Biggest chains</h2><p>One person's link, and the links of everyone it brought.</p>"
                     + _table(("Started in", "Brought", "Councils", "Farthest"),
                              [(place([a]), len(got), len({r.council for r in got}), _miles(max(km(a, r) for r in got)))
                               for a, got in trees[:10] if len(got) > 1]))
        pairs = sorted(((km(known[r.by], r), known[r.by], r) for r in people if r.by in known), key=lambda p: -p[0])
        # one line for each pair of places
        far = list({(a.district, b.district): (f"{place([a])} to {place([b])}", _miles(d))
                    for d, a, b in reversed(pairs) if d >= 50}.values())[::-1][:8]
        if far:
            parts.append("<h2>Longest links</h2>" + _table(("From and to", "Apart"), far))
    parts.append("<p class=k>No names or addresses here. Each dot is moved to the middle of a square more than a mile wide.</p>")
    return f"""<!doctype html><html lang="en-GB"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="60">
<title>Who brought whom</title><style>
body{{margin:0 auto;max-width:620px;padding:32px 20px;font:16px/1.5 system-ui,-apple-system,sans-serif;color:#302323;background:#fff}}
h1{{font-size:26px;line-height:1.2;margin:0 0 6px}}h2{{font-size:19px;margin:36px 0 4px}}p{{margin:0 0 16px}}.v{{font-size:20px;font-weight:600;margin:20px 0}}
table{{width:100%;border-collapse:collapse;margin:0 0 16px;font-variant-numeric:tabular-nums}}
th,td{{text-align:right;vertical-align:top;padding:10px 0 10px 12px;border-bottom:1px solid #e6e1d7;font-weight:400}}td{{white-space:nowrap}}
th:first-child{{text-align:left;padding-left:0}}tr:first-child th{{font-weight:700}}
svg{{display:block;width:100%;height:auto;margin:8px 0 12px;overflow:hidden}}
.c path{{fill:#f3efe6;stroke:var(--edge,#fff);stroke-width:var(--u)}}.i path{{fill:none;stroke:#302323;stroke-opacity:.38;stroke-width:calc(var(--u)*1.2)}}
svg .l{{fill:#0b7a75}}svg .o{{fill:#d98324}}svg .l,svg .o{{stroke:#fff;stroke-width:calc(var(--u)*.8)}}
.n{{fill:#302323}}.s{{stroke:#302323;stroke-width:calc(var(--u)*1.5)}}.b{{fill:none;stroke:#302323;stroke-width:var(--u)}}
text{{fill:#fff;text-anchor:middle;font-weight:700}}text.t{{fill:#302323;text-anchor:start;font-weight:400}}
.k{{color:#6e6363;font-size:14px}}.k span{{white-space:nowrap;margin-right:12px}}.k i{{display:inline-block;width:10px;height:10px;border-radius:50%;margin:0 5px 0 0}}
i.l{{background:#0b7a75}}i.o{{background:#d98324}}i.n{{background:#302323}}
</style></head><body>{''.join(parts)}</body></html>"""


def page() -> str:
    """At most CACHE_SECONDS old, however many people have it open."""
    global _page
    with _lock:
        if _page and time.monotonic() - _page[0] < CACHE_SECONDS:
            return _page[1]
        db = session_factory()()
        try:
            svg = uk_map.map_svg(db) or ""
            outline = "".join(f'<path d="{d}"/>' for d in re.findall(r' d="([^"]+)"', svg))
            out = render(residents(db), outline, datetime.now(UTC))
        finally:
            db.close()
        _page = (time.monotonic(), out)
        return out
