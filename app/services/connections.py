"""Who brought whom, and where residents gather: a private page at /check/<token>, next to the home
page test's. The token comes from a key on the server (app/tools/connections.py prints the address).

The site is public and links get passed on, so nothing on the page points at anyone: no names,
streets, full postcodes or numbers, and every dot is moved to the middle of a square about 2 km wide.
The same goes for the data inside it: it holds nothing the page doesn't show. The page itself, a map
to zoom, tap and play through the days, is app/data/connections.html.

A hotspot is five or more residents, each within a kilometre of another. It's worked out from where
people live, not from invite links, so it also shows places where word spread without one.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
FAR_KM = 50
PAGE = Path(__file__).resolve().parent.parent / "data" / "connections.html"
# To find your way by: name, where, and how far in you have to be before it shows
TOWNS = (
    ("London", 51.507, -0.128, 2), ("Birmingham", 52.480, -1.903, 0), ("Manchester", 53.480, -2.242, 0),
    ("Leeds", 53.800, -1.549, 2), ("Newcastle", 54.978, -1.613, 0), ("Edinburgh", 55.953, -3.188, 0),
    ("Glasgow", 55.864, -4.252, 2), ("Belfast", 54.597, -5.930, 0), ("Cardiff", 51.481, -3.179, 0),
    ("Bristol", 51.454, -2.588, 2), ("Exeter", 50.725, -3.527, 0), ("Norwich", 52.628, 1.299, 0),
    ("Liverpool", 53.408, -2.991, 2), ("Sheffield", 53.381, -1.470, 2), ("Nottingham", 52.954, -1.158, 2),
    ("Cambridge", 52.205, 0.119, 2), ("Oxford", 51.752, -1.258, 2), ("Southampton", 50.909, -1.404, 2),
    ("Brighton", 50.822, -0.137, 2), ("Swindon", 51.556, -1.780, 3), ("Colchester", 51.889, 0.904, 3),
    ("Barnsley", 53.553, -1.482, 4), ("Inverness", 57.478, -4.225, 0), ("Aberdeen", 57.150, -2.094, 0),
    ("Plymouth", 50.376, -4.143, 2), ("Swansea", 51.621, -3.944, 2), ("York", 53.960, -1.080, 2),
)

_lock = threading.Lock()
_page: tuple[float, str, str] | None = None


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


def hotspots(people: list[Resident], near: float = NEAR_KM, least: int = HOTSPOT) -> list[list[Resident]]:
    """Groups of `least` or more where everyone is within `near` km of someone else in it, biggest first."""
    squares: dict[tuple[int, int], list[int]] = defaultdict(list)
    square = lambda r: (math.floor(r.lat * 100 / near), math.floor(r.lng * 50 / near))
    for i, r in enumerate(people):  # squares at least `near` km each way, as far north as Shetland
        squares[square(r)].append(i)
    seen, out = set(), []
    for i in range(len(people)):
        if i in seen:
            continue
        seen.add(i)
        group, look = [], [i]
        while look:
            k = look.pop()
            group.append(people[k])
            y, x = square(people[k])
            for j in (j for dy in (-1, 0, 1) for dx in (-1, 0, 1) for j in squares.get((y + dy, x + dx), ())):
                if j not in seen and km(people[k], people[j]) <= near:
                    seen.add(j)
                    look.append(j)
        if len(group) >= least:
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


# ---- the page -------------------------------------------------------------------------------------

def _dot(r: Resident) -> tuple[float, float]:
    """On the map, at the middle of a square about 2 km wide: never where they live."""
    return uk_map.project((math.floor(r.lng / 0.03) + 0.5) * 0.03, (math.floor(r.lat / 0.02) + 0.5) * 0.02)


def _miles(distance_km: float) -> str:
    n = round(distance_km / KM_A_MILE)
    return "Under a mile" if n < 1 else f"{n:,} {'mile' if n == 1 else 'miles'}"


def data(people: list[Resident], now: datetime) -> dict:
    """What the page draws from. A person is a square, a day and a district: anything more goes nowhere."""
    n = {r.id: i for i, r in enumerate(people)}
    known = {r.id: r for r in people}
    uk_day = lambda at: at.astimezone(UK).date()
    start = min((uk_day(r.joined) for r in people), default=uk_day(now))
    areas = sorted({place([r]) for r in people})
    index = {a: i for i, a in enumerate(areas)}
    spots = hotspots([r for r in people if r.on])
    seen: Counter = Counter()
    named = []
    for g in spots:  # two hotspots can share a name
        name = place(g)
        seen[name] += 1
        named.append((f"{name} ({seen[name]})" if seen[name] > 1 else name, g))
    pairs = sorted(((km(known[r.by], r), r) for r in people if r.by in known), key=lambda p: -p[0])
    far = {}
    for d, r in pairs:  # one for each pair of places
        if d >= FAR_KM:
            far.setdefault((known[r.by].district, r.district), [n[r.id], _miles(d)])
    return {
        "now": now.astimezone(UK).strftime("%H:%M on %-d %B"),
        "start": start.isoformat(),
        "days": (uk_day(now) - start).days,
        "least": HOTSPOT,
        "places": areas,
        "towns": [[name, *(round(v, 1) for v in uk_map.project(lng, lat)), near] for name, lat, lng, near in TOWNS],
        "people": [[*(round(v, 1) for v in _dot(r)), n.get(r.by, -1), (uk_day(r.joined) - start).days, int(r.on),
                    index[place([r])], int(r.by is not None)] for r in people],
        "spots": [{"name": name, "who": [n[r.id] for r in g], "fresh": sum(r.joined > now - DAY for r in g)}
                  for name, g in named],
        "chains": [[n[a.id], len(got), len({r.council for r in got}), _miles(max(km(a, r) for r in got))]
                   for a, got in chains(people)[:10] if len(got) > 1],
        "far": list(far.values())[:8],
    }


def _json(value: object) -> str:
    """Safe inside a script tag."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def render(found: dict, outline: str) -> str:
    return PAGE.read_text(encoding="utf-8").replace("__OUTLINE__", _json(outline)).replace("__DATA__", _json(found))


def _now() -> tuple[str, str]:
    """The page and its data. At most CACHE_SECONDS old, however many people have it open."""
    global _page
    with _lock:
        if _page and time.monotonic() - _page[0] < CACHE_SECONDS:
            return _page[1:]
        db = session_factory()()
        try:
            found = data(residents(db), datetime.now(UTC))
            outline = "".join(re.findall(r' d="([^"]+)"', uk_map.map_svg(db) or ""))
        finally:
            db.close()
        _page = (time.monotonic(), render(found, outline), _json(found))
        return _page[1:]


def page() -> str:
    return _now()[0]


def page_data() -> str:
    """Just the data: an open page asks for it every minute."""
    return _now()[1]
