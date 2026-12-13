"""
The UK council map on the home page: every council shaded by how many residents it has, the
visitor's own council picked out from their IP address, and the top 10.

Two prepared assets, built by app.tools.build_map on the server (it's the only machine that can
reach the sources) and kept in the database so they survive deploys:
  uk_map_svg     every council's outline (ONS Local Authority Districts, ultra-generalised,
                 Open Government Licence), projected and simplified to one small SVG
  ip_councils    UK IP ranges -> council, from DB-IP's free City Lite file (CC BY 4.0), with
                 each range's town placed in the council whose outline contains it

The IP lookup happens on our server: no visitor's address goes to anyone else, and the guess
isn't stored. It's a town-level guess and wrong for some people (mobile networks especially),
so it's not used for London or other big cities, where it was wrong more often than right.
"""
import array
import bisect
import ipaddress
import json
import math
import struct
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

MAGIC = b"BJIP1"
LAT0 = math.radians(54.5)
SCALE = 100.0  # px per degree of latitude
LON_MIN, LAT_MAX = -8.75, 60.95  # top-left of the projection (covers Shetland and Fermanagh)


# ------------------------------------------------------------------ building (server-side tool)

def project(lon: float, lat: float) -> tuple[float, float]:
    """Equirectangular, squeezed east-west for the UK's latitude: simple and good enough at this size."""
    return (lon - LON_MIN) * math.cos(LAT0) * SCALE, (LAT_MAX - lat) * SCALE


def _rings(geom: dict) -> list[list[list[list[float]]]]:
    """Polygons as [exterior, *holes], each ring a list of [lon, lat]."""
    if geom["type"] == "Polygon":
        return [geom["coordinates"]]
    if geom["type"] == "MultiPolygon":
        return list(geom["coordinates"])
    return []


def _fields(props: dict) -> tuple[str, str]:
    """ONS renames its columns every release (LAD24CD, LAD26CD...): find the code and name."""
    code = next(v for k, v in props.items() if k.upper().startswith("LAD") and k.upper().endswith("CD"))
    name = next(v for k, v in props.items() if k.upper().startswith("LAD") and k.upper().endswith("NM"))
    return code, name


def councils_from_geojson(gj: dict) -> list[dict]:
    out = []
    for f in gj.get("features", []):
        code, name = _fields(f.get("properties") or {})
        polys = _rings(f["geometry"])
        lons = [p[0] for poly in polys for p in poly[0]]
        lats = [p[1] for poly in polys for p in poly[0]]
        if not lons:
            continue
        out.append({"gss": code, "name": name, "polys": polys,
                    "bbox": (min(lons), min(lats), max(lons), max(lats))})
    return out


def build_svg(councils: list[dict]) -> str:
    paths, maxx, maxy = [], 0.0, 0.0
    for c in councils:
        parts = []
        for poly in c["polys"]:
            for ring in poly:
                pts, last = [], None
                for lon, lat in ring:
                    x, y = project(lon, lat)
                    p = (round(x), round(y))
                    maxx, maxy = max(maxx, x), max(maxy, y)
                    if p != last:
                        pts.append(p)
                        last = p
                if len(pts) >= 3:
                    parts.append("M" + " ".join(f"{x},{y}" for x, y in pts) + "Z")
        if parts:
            name = c["name"].replace("&", "&amp;").replace('"', "&quot;")
            paths.append(f'<path data-gss="{c["gss"]}" data-name="{name}" d="{"".join(parts)}"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {math.ceil(maxx)} {math.ceil(maxy)}">'
            + "".join(paths) + "</svg>")


def _inside(lon: float, lat: float, ring: list[list[float]]) -> bool:
    hit, j = False, len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            hit = not hit
        j = i
    return hit


def council_at(councils: list[dict], lon: float, lat: float) -> str | None:
    """The council whose outline contains the point; else the nearest one (a town on the coast
    can fall just outside the simplified outline)."""
    for c in councils:
        x0, y0, x1, y1 = c["bbox"]
        if x0 <= lon <= x1 and y0 <= lat <= y1:
            for poly in c["polys"]:
                if _inside(lon, lat, poly[0]) and not any(_inside(lon, lat, h) for h in poly[1:]):
                    return c["gss"]
    best, dist = None, 0.25  # degrees: further than ~25km out to sea isn't the UK we know
    for c in councils:
        x0, y0, x1, y1 = c["bbox"]
        d = math.hypot(max(x0 - lon, 0, lon - x1), max(y0 - lat, 0, lat - y1))
        if d < dist:
            best, dist = c["gss"], d
    return best


# A single location covering more than this share of the UK's addresses isn't a real place: it's
# the table's "somewhere in the UK / London" default (half of all UK IPv4 sat on one spot in
# Westminster, Nov 2026) or a data centre. Visitors there get no council rather than a wrong one.
VAGUE_SHARE = 0.01
# DB-IP gives a place name with each point. Points with the same name close together are one
# place (Newport in Wales and Newport on Wight are two). If one council holds most of a place's
# addresses, every point of that place goes to it ("Oxford" points spilling into the Vale are
# still Oxford). If none does (plain "London" across 30 boroughs), the place is left out.
PLACE_RADIUS = 0.4        # degrees: same name within this of the first point = same place
PLACE_DOMINANT = 0.6      # share of the place's addresses one council needs


def build_ip_table(rows, councils: list[dict], vague_share: float | None = VAGUE_SHARE,
                   report: list | None = None) -> bytes:
    """rows: (ip_start, ip_end, country, lat, lon) strings from DB-IP City Lite. UK rows only are
    kept, each town placed once, locations too vague to mean anything dropped (vague_share),
    neighbouring ranges in the same council merged. `report` collects what was dropped."""
    uk = []
    size: dict[tuple[str, str, int], int] = {}
    total = {4: 0, 6: 0}
    place: dict[tuple[str, str], str] = {}
    for row in rows:
        start, end, country, lat, lon = row[:5]
        if country != "GB":
            continue
        if len(row) > 5 and row[5]:
            place[(lat, lon)] = row[5]
        a, b = ipaddress.ip_address(start), ipaddress.ip_address(end)
        if a.version == 4:
            n = int(b) - int(a) + 1
        else:
            n = (int(b) >> 64) - (int(a) >> 64) + 1
        uk.append((a, b, lat, lon))
        size[(lat, lon, a.version)] = size.get((lat, lon, a.version), 0) + n
        total[a.version] += n
    vague = set()
    if vague_share is not None:
        for (lat, lon, ver), n in size.items():
            if total[ver] and n / total[ver] > vague_share:
                vague.add((lat, lon))
                if report is not None:
                    report.append((lat, lon, ver, round(100 * n / total[ver], 1)))
    at: dict[tuple[str, str], str | None] = {}
    for key in {(lat, lon) for _, _, lat, lon in uk} - vague:
        try:
            at[key] = council_at(councils, float(key[1]), float(key[0]))
        except ValueError:
            at[key] = None
    weight = {}
    for (lat, lon, ver), n in size.items():
        if total[ver]:
            weight[(lat, lon)] = weight.get((lat, lon), 0) + n / total[ver]
    groups: dict[str, list] = {}
    for key in sorted(at, key=lambda k: -weight.get(k, 0)):
        name = place.get(key)
        if not name or not at[key]:
            continue
        lat, lon = float(key[0]), float(key[1])
        for g in groups.setdefault(name, []):
            if abs(g["lat"] - lat) <= PLACE_RADIUS and abs(g["lon"] - lon) <= PLACE_RADIUS:
                g["keys"].append(key)
                break
        else:
            groups[name].append({"lat": lat, "lon": lon, "keys": [key]})
    for name, gs in groups.items():
        for g in gs:
            by: dict[str, float] = {}
            for k in g["keys"]:
                by[at[k]] = by.get(at[k], 0) + weight.get(k, 0)
            best = max(by, key=by.get)
            share = by[best] / (sum(by.values()) or 1)
            for k in g["keys"]:
                at[k] = best if share >= PLACE_DOMINANT else None
            if share < PLACE_DOMINANT and report is not None:
                report.append((name, len(by)))
    v4: list[list] = []
    v6: list[list] = []
    for a, b, lat, lon in uk:
        key = (lat, lon)
        if key in vague:
            continue
        gss = at[key]
        if not gss:
            continue
        if a.version == 4:
            s_, e, dst = int(a), int(b), v4
        else:
            s_, e, dst = int(a) >> 64, int(b) >> 64, v6
        if dst and dst[-1][2] == gss and dst[-1][1] + 1 >= s_:
            dst[-1][1] = max(dst[-1][1], e)
        else:
            dst.append([s_, e, gss])
    codes = sorted({r[2] for r in v4 + v6})
    idx = {g: i for i, g in enumerate(codes)}
    out = [MAGIC, struct.pack("<H", len(codes)), b"".join(g.encode().ljust(9, b" ") for g in codes)]
    v4.sort()
    v6.sort()
    out.append(struct.pack("<I", len(v4)))
    out += [struct.pack("<IIH", s, e, idx[g]) for s, e, g in v4]
    out.append(struct.pack("<I", len(v6)))
    out += [struct.pack("<QQH", s, e, idx[g]) for s, e, g in v6]
    return b"".join(out)


# ------------------------------------------------------------------ runtime

class IpTable:
    def __init__(self, blob: bytes):
        if not blob.startswith(MAGIC):
            raise ValueError("not an ip_councils table")
        o = len(MAGIC)
        (n,) = struct.unpack_from("<H", blob, o); o += 2
        self.codes = [blob[o + 9 * i:o + 9 * i + 9].decode().strip() for i in range(n)]; o += 9 * n
        self.s4, self.e4, self.i4 = array.array("I"), array.array("I"), array.array("H")
        (n4,) = struct.unpack_from("<I", blob, o); o += 4
        for s, e, i in struct.iter_unpack("<IIH", blob[o:o + 10 * n4]):
            self.s4.append(s); self.e4.append(e); self.i4.append(i)
        o += 10 * n4
        self.s6, self.e6, self.i6 = array.array("Q"), array.array("Q"), array.array("H")
        (n6,) = struct.unpack_from("<I", blob, o); o += 4
        for s, e, i in struct.iter_unpack("<QQH", blob[o:o + 18 * n6]):
            self.s6.append(s); self.e6.append(e); self.i6.append(i)

    def lookup(self, ip: str) -> str | None:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return None
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        if a.version == 4:
            v, s, e, ix = int(a), self.s4, self.e4, self.i4
        else:
            v, s, e, ix = int(a) >> 64, self.s6, self.e6, self.i6
        k = bisect.bisect_right(s, v) - 1
        return self.codes[ix[k]] if k >= 0 and v <= e[k] else None


_lock = threading.Lock()
_cache: dict[str, tuple[float, object]] = {}
ASSET_TTL = 3600
BOARD_TTL = 300


def _asset(db: Session, name: str):
    from app.models import Asset

    with _lock:
        hit = _cache.get(name)
        if hit and time.monotonic() - hit[0] < ASSET_TTL:
            return hit[1]
    row = db.get(Asset, name)
    val = None
    if row is not None:
        val = IpTable(row.data) if name == "ip_councils" else row.data.decode()
    with _lock:
        _cache[name] = (time.monotonic(), val)
    return val


def save_asset(db: Session, name: str, data: bytes) -> None:
    from app.models import Asset

    row = db.get(Asset, name) or Asset(name=name)
    row.data, row.updated_at = data, datetime.now(timezone.utc)
    db.add(row)
    db.flush()
    with _lock:
        _cache.pop(name, None)


def map_svg(db: Session) -> str | None:
    return _asset(db, "uk_map_svg")


def council_for_ip(db: Session, ip: str) -> str | None:
    table = _asset(db, "ip_councils")
    return table.lookup(ip) if table else None


def _counts(db: Session) -> list[dict]:
    from app.models import Council, Property, User, UserStatus

    with _lock:
        hit = _cache.get("board")
        if hit and time.monotonic() - hit[0] < BOARD_TTL:
            return hit[1]
    rows = db.execute(
        select(Council.gss_code, Council.name, func.count(User.id))
        .join(Property, Property.council_id == Council.id)
        .join(User, User.property_id == Property.id)
        .where(User.status == UserStatus.active, func.coalesce(User.lookup_source, "") != "seed")
        .group_by(Council.gss_code, Council.name)).all()
    board = sorted(({"gss": g, "name": n, "count": c} for g, n, c in rows if c),
                   key=lambda r: (-r["count"], r["name"]))
    with _lock:
        _cache["board"] = (time.monotonic(), board)
    return board


# Big cities. An IP address only places someone at their broadband provider's nearest exchange or
# gateway, which in a city is often in the next borough or council (a Camden office showed as
# Southwark, Dec 2026), so naming a council there is more often wrong than right. Visitors from
# these places get the general map instead of a guessed council.
NO_GUESS_PREFIXES = (
    "E09",  # London boroughs
    "E08",  # metropolitan boroughs: Greater Manchester, West Midlands, West Yorkshire, Merseyside,
            # South Yorkshire, Tyne and Wear
)
NO_GUESS_COUNCILS = {
    "E06000023",  # Bristol
    "E06000018",  # Nottingham
    "E06000016",  # Leicester
    "E06000015",  # Derby
    "E06000010",  # Kingston upon Hull
    "E06000026",  # Plymouth
    "E06000044",  # Portsmouth
    "E06000045",  # Southampton
    "E06000043",  # Brighton and Hove
    "E06000021",  # Stoke-on-Trent
    "S12000049",  # Glasgow
    "S12000036",  # Edinburgh
    "W06000015",  # Cardiff
    "N09000003",  # Belfast
}


def guessable(gss: str | None) -> bool:
    """Whether we name the visitor's council from their IP: not in London or other big cities."""
    return bool(gss) and not gss.startswith(NO_GUESS_PREFIXES) and gss not in NO_GUESS_COUNCILS


def summary(db: Session, ip: str | None) -> dict:
    """What the home page map shows: every council's count, the top 10, and (given an IP) the
    visitor's council. The website passes no IP, so "you" is always None there."""
    board = _counts(db)
    counts = {r["gss"]: r["count"] for r in board}
    you = None
    gss = council_for_ip(db, ip) if ip else None
    if guessable(gss):
        count = counts.get(gss, 0)
        name = next((r["name"] for r in board if r["gss"] == gss), None) or _name_on_map(db, gss)
        rank = (1 + sum(1 for r in board if r["count"] > count)) if count else None
        you = {"gss": gss, "name": name, "count": count, "rank": rank}
    return {"counts": counts, "top": board[:10], "you": you}


def _name_on_map(db: Session, gss: str) -> str | None:
    """A council nobody has joined from yet has no row of ours: its name from the map."""
    from app.models import Council

    c = db.scalar(select(Council.name).where(Council.gss_code == gss))
    if c:
        return c
    svg = map_svg(db) or ""
    i = svg.find(f'data-gss="{gss}" data-name="')
    if i < 0:
        return None
    i += len(f'data-gss="{gss}" data-name="')
    return svg[i:svg.find('"', i)].replace("&quot;", '"').replace("&amp;", "&")


def reset_cache() -> None:
    with _lock:
        _cache.clear()


__all__ = ["build_svg", "build_ip_table", "councils_from_geojson", "summary", "map_svg", "guessable",
           "council_for_ip", "save_asset", "reset_cache", "IpTable", "json"]
