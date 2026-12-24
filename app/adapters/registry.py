"""
Council registry: which adapter serves which local authority, and what it needs.

Built from UKBinCollectionData's tests/input.json, which lists every council module with
its LAD24CD (GSS code) and sample parameters. We read it from the installed package so
`pip install -U uk-bin-collection` picks up new councils with no code change.
"""
import importlib.metadata
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.adapters import newer


@dataclass(frozen=True)
class AdapterSpec:
    module: str
    gss_code: str
    name: str
    url: str
    skip_get_url: bool = False
    needs_uprn: bool = False
    needs_postcode: bool = False
    needs_house_number: bool = False
    needs_browser: bool = False
    note: str = ""
    params: dict = field(default_factory=dict)
    placeholder: str = ""  # the X-run in the URL that the UPRN replaces
    sample_id: str = ""  # the UPRN in the library's sample URL (for the sweep)
    needs_council_id: bool = False  # URL wants the council's own property id, not a UPRN
    # needs_* = everything the scraper may read: what we collect and pass. requires = what
    # it can't run without (the library's own sample call + a UPRN in the URL). Code reads
    # like kwargs.get("uprn") are often optional, so they must not block a lookup.
    requires: frozenset = frozenset()
    # The scraper reads a council page whose address is built from the home's details:
    # {uprn}, {postcode}, {address} (URL-quoted). See URL_TEMPLATES.
    url_template: str = ""


def _url_id(v: dict) -> tuple[str, str, bool]:
    """
    (placeholder, sample id, needs_council_id) from the URL template. Some modules put the
    UPRN in the URL instead of taking a uprn argument ('/property/XXXXXXXXXX'); input.json
    then has no "uprn" key, so without this we never asked for one and the URL went out
    with a literal XXXX in it. Templates with a council-specific id (Bromley, Kingston,
    Antrim...) can't be filled from an address lookup and are left unsupported.
    """
    tpl = v.get("wiki_command_url_override") or ""
    runs = re.findall(r"X{4,}", tpl)
    if not runs:
        return "", "", False
    ph = runs[0]
    i = tpl.find(ph)
    before = tpl[:i].lower()
    uprn = len(runs) == 1 and (len(ph) == 8 or before.endswith(("uprn=", "/property/")))
    if not uprn:
        return "", "", True
    prefix, suffix, sample = tpl[:i], tpl[i + len(ph):], v.get("url", "")
    sid = ""
    if sample.startswith(prefix) and (not suffix or sample.endswith(suffix)):
        sid = sample[len(prefix):len(sample) - len(suffix) if suffix else None]
    return ph, sid, False


def _input_json_path() -> Path:
    import uk_bin_collection

    root = Path(list(uk_bin_collection.__path__)[0])
    return root / "tests" / "input.json"


def library_input() -> dict[str, dict]:
    """The library's input.json, with what changed for the councils we've taken from a newer one."""
    data = json.loads(_input_json_path().read_text())
    for module, changes in newer.INPUT.items():
        data[module] = {k: v for k, v in {**data.get(module, {}), **changes}.items() if v is not None}
    return data


def library_version() -> str:
    try:
        return importlib.metadata.version("uk-bin-collection")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


@lru_cache
def load_specs() -> dict[str, AdapterSpec]:
    """gss_code -> AdapterSpec. Councils without a LAD code are skipped (can't be routed)."""
    data = library_input()
    specs: dict[str, AdapterSpec] = {}
    for module, v in data.items():
        gss = _gss(module, v)
        if not gss:
            continue
        spec = _spec(module, v, gss)
        if spec.needs_council_id:
            continue
        # A few modules cover several councils.
        for extra in [*(v.get("supported_councils_LAD24CD", []) or []), *ALSO_SERVES.get(module, [])]:
            specs.setdefault(extra, spec)
        specs.setdefault(gss, spec)
    # Councils the library has no scraper for, served by our own (overrides.py).
    for gss, spec in CUSTOM.items():
        specs.setdefault(gss, spec)
    return specs


def _gss(module: str, v: dict) -> str | None:
    """The council a module serves. input.json's own code first, unless it's known wrong."""
    if module in LAD_FIX:
        return LAD_FIX[module]
    if "deprecated" in (v.get("wiki_name") or "").lower():
        return None  # a newer module for the same council exists; don't let this one win
    return v.get("LAD24CD") or MISSING_LAD.get(module)


def _source(module: str) -> str:
    """The library's own code for a council; empty for one of ours."""
    import uk_bin_collection

    folder = Path(list(uk_bin_collection.__path__)[0]) / "uk_bin_collection" / "councils"
    if module in newer.COUNCILS:
        folder = Path(newer.__file__).parent
    try:
        return (folder / f"{module}.py").read_text()
    except OSError:
        return ""


def hosts(spec: AdapterSpec) -> set[str]:
    """The council sites a scraper asks: many ask another one than the page it's listed under."""
    said = f"{spec.url} {_source(spec.module)}"
    # Some forms are at the supplier's own address for the council, not one ending gov.uk (East Cambridgeshire)
    return {*re.findall(r"https?://([\w.-]+\.gov\.uk)", said), *re.findall(r"[\w-]+\.achieveservice\.com", said)}


@lru_cache(maxsize=None)
def _code_needs(module: str) -> frozenset[str]:
    """
    What the scraper actually reads, from its source: kwargs.get("uprn"), check_paon(...).
    input.json's sample keys miss ~30 of these (Brighton's uprn, Haringey's house number,
    Westminster's postcode...), and every miss was a council that silently got no input
    and failed. The code is the ground truth; input.json is just one example call.
    """
    src = _source(module)
    keys = set(re.findall(r"kwargs(?:\.get\(|\[)\s*[\"'](\w+)[\"']", src))
    for fn, key in (("check_uprn(", "uprn"), ("check_paon(", "paon"), ("check_postcode(", "postcode")):
        if fn in src:
            keys.add(key)
    return frozenset(keys)


def _spec(module: str, v: dict, gss: str) -> AdapterSpec:
    ph, sid, council_id = _url_id(v)
    code = _code_needs(module)
    if module in URL_TEMPLATES:
        return AdapterSpec(
            module=module, gss_code=gss, name=v.get("wiki_name", module),
            url=URL_TEMPLATES[module], url_template=URL_TEMPLATES[module],
            needs_uprn=True, needs_postcode=True, needs_browser="web_driver" in v,
            note=v.get("wiki_note", ""), requires=frozenset({"uprn"}))
    if _is_societyworks(module):
        # FixMyStreet WasteWorks councils (Bromley, Kingston, Sutton, Bexley...). The sample
        # URL carries the council's own property id, but the shared scraper resolves a UPRN
        # (or postcode + house number) itself. Give it the bare site, never a sample id.
        base = re.sub(r"waste/.*$", "", v.get("wiki_command_url_override") or v.get("url", ""))
        return AdapterSpec(
            module=module, gss_code=gss, name=v.get("wiki_name", module), url=base,
            needs_uprn=True, needs_postcode=True, needs_house_number=True,
            needs_browser=False, note=v.get("wiki_note", ""))
    return AdapterSpec(
            placeholder=ph,
            sample_id=sid,
            needs_council_id=council_id,
            module=module,
            gss_code=gss,
            name=v.get("wiki_name", module),
            url=v.get("wiki_command_url_override") or v.get("url", ""),
            skip_get_url=bool(v.get("skip_get_url", False)),
            needs_uprn="uprn" in v or bool(ph) or "uprn" in code,
            needs_postcode="postcode" in v or "postcode" in code,
            needs_house_number="house_number" in v or "paon" in v
            or bool(code & {"paon", "number", "house_number"}),
            needs_browser="web_driver" in v,
            note=v.get("wiki_note", ""),
            params={k: v[k] for k in ("url", "skip_get_url") if k in v},
            requires=frozenset(
                ({"uprn"} if "uprn" in v or ph else set())
                | ({"house_number"} if "house_number" in v or "paon" in v else set())),
        )


@lru_cache(maxsize=None)
def _is_societyworks(module: str) -> bool:
    import uk_bin_collection

    f = Path(list(uk_bin_collection.__path__)[0]) / "uk_bin_collection" / "councils" / f"{module}.py"
    try:
        return "SocietyWorksClass" in f.read_text()
    except OSError:
        return False


# Council pages addressed by the home's own details. The library's sample URL for these
# has a council-specific id baked in, so they used to be skipped as unroutable.
URL_TEMPLATES = {
    # Server-rendered; uprn + address + postcode are enough (usrn/e/n are optional).
    "WakefieldCityCouncil": "https://www.wakefield.gov.uk/where-i-live/?uprn={uprn}&a={address}&p={postcode}",
    # These three carried the library's example address and nothing swapped it, so everyone got
    # that home's dates (Stroud, 22 Dec 2026: a resident was told the wrong week).
    "StroudDistrictCouncil": "https://www.stroud.gov.uk/my-house?uprn={uprn}&postcode={postcode}",
    "OldhamCouncil": "https://portal.oldham.gov.uk/bincollectiondates/details?uprn={uprn}",
    "StaffordBoroughCouncil": "https://www.staffordbc.gov.uk/address/{uprn}",
}


# Library modules that ship without a LAD24CD in input.json, so they'd never be routed and
# the council would look "unsupported". Codes are ONS LAD codes.
MISSING_LAD = {
    "WestminsterCityCouncil": "E09000033",
    "BridgendCountyBoroughCouncil": "W06000013",
    "CaerphillyCountyBoroughCouncil": "W06000018",
    "ClackmannanshireCouncil": "S12000005",
    "CneSiarCouncil": "S12000013",
    "EastHampshireDC": "E07000085",
    "InverclydeCouncil": "S12000018",
    "IsleOfWightCouncil": "E06000046",
    "MerthyrTydfilCountyBoroughCouncil": "W06000024",
    "OrkneyIslandsCouncil": "S12000023",
    "ScottishBordersCouncil": "S12000026",
    "ShetlandIslandsCouncil": "S12000027",
    "SouthendOnSeaCityCouncil": "E06000033",
    "TamworthBoroughCouncil": "E07000199",
    "TorfaenCouncil": "W06000020",
}

# input.json codes that are wrong, checked against the library's own council boundaries
# (Local_Authority_Boundaries.geojson). Each one sent a whole council's residents to the
# wrong scraper or to none: Gosport carried Stroud's code, so Stroud got Gosport's
# scraper; North Warwickshire carried Rugby's, so Rugby got North Warwickshire's.
# tests/test_registry.py re-checks every code on each library upgrade.
LAD_FIX: dict[str, str | None] = {
    "GosportBoroughCouncil": "E07000088",            # had E07000082 (Stroud)
    "NorthWarwickshireBoroughCouncil": "E07000218",  # had E07000220 (Rugby)
    "EastHertsCouncil": "E07000242",                 # had E07000097 (pre-2019 code)
    "HarrogateBoroughCouncil": None,                 # merged into North Yorkshire (own module)
    "EdenDistrictCouncil": None,                     # Westmorland and Furness module covers it
}
# Modules that serve more than the one council input.json names.
ALSO_SERVES: dict[str, list[str]] = {
    "AdurAndWorthingCouncils": ["E07000229"],  # Worthing (input.json lists Adur only)
}
# Our own scrapers for councils with no library module. Key = GSS code; the spec's module
# name is the key in overrides.OVERRIDES.
CUSTOM: dict[str, AdapterSpec] = {
    "E09000020": AdapterSpec(
        module="BinBotKensingtonAndChelsea", gss_code="E09000020",
        name="Kensington and Chelsea", url="https://www.rbkc.gov.uk/bincollections/default.aspx",
        needs_postcode=True, needs_house_number=True,
        note="Street lookup; the street comes from the address, the number picks the row."),
    # Cotswold: the library module drives a browser (~27s, fragile). This asks the council's
    # Salesforce site directly (~3s), so it goes first (CUSTOM_FIRST); the browser one is the
    # fallback if the council changes its site.
    "E07000079": AdapterSpec(
        module="BinBotCotswoldDirect", gss_code="E07000079", name="Cotswold",
        url="https://community.cotswold.gov.uk/s/waste-collection-enquiry",
        needs_postcode=True, needs_house_number=True,
        note="Salesforce flow, no browser: address lookup, then the flow's collection table."),
    # Forest of Dean: the same Salesforce form as Cotswold on the council's own site (Ubico runs
    # both), client code "FOD". ~3s instead of the library's ~24s browser run.
    "E07000080": AdapterSpec(
        module="BinBotForestOfDeanDirect", gss_code="E07000080", name="Forest of Dean",
        url="https://community.fdean.gov.uk/s/waste-collection-enquiry",
        needs_postcode=True, needs_house_number=True,
        note="Salesforce flow, no browser: address lookup, then the flow's collection table."),
    # Gloucester: the council's AchieveForms lookups asked directly by UPRN (~5s) instead of
    # the library's browser run (~23s); the browser one stays as the fallback.
    "E07000081": AdapterSpec(
        module="BinBotGloucesterDirect", gss_code="E07000081", name="Gloucester",
        url="https://gloucester-self.achieveservice.com/service/Bins___Check_your_bin_day",
        needs_uprn=True, needs_postcode=True, requires=frozenset({"uprn"}),
        note="AchieveForms lookups, no browser: bins by UPRN, then each bin's round and next date."),
    # Somerset: moved to iTouchVision's portal (Nov 2026); the library module still drives
    # the old somerset.gov.uk form in a browser and times out. This asks the portal directly
    # by UPRN (~1s) and goes first (CUSTOM_FIRST); the browser one stays as the fallback.
    "E06000066": AdapterSpec(
        module="BinBotSomersetDirect", gss_code="E06000066", name="Somerset",
        url="https://iportal.itouchvision.com/icollectionday/collection-day/",
        needs_uprn=True, needs_postcode=True, requires=frozenset({"uprn"}),
        note="iTouchVision portal, no browser: one encrypted request by UPRN."),
    # Waltham Forest: the council's own lookup by UPRN (~4s); the library's browser run timed out
    # (22 Dec 2026) and stays as the fallback.
    "E09000031": AdapterSpec(
        module="BinBotWalthamForestDirect", gss_code="E09000031", name="Waltham Forest",
        url="https://portal.walthamforest.gov.uk/",
        needs_uprn=True, needs_postcode=True, requires=frozenset({"uprn"}),
        note="AchieveForms lookup, no browser: one request by UPRN."),
    # Shropshire: the council's new site (Dec 2026), asked directly (~1s). The library's still reads the old one.
    "E06000051": AdapterSpec(
        module="BinBotShropshire", gss_code="E06000051", name="Shropshire",
        url="https://bins.shropshire.gov.uk/",
        needs_uprn=True, needs_postcode=True, needs_house_number=True, requires=frozenset({"postcode"}),
        note="JSON, no browser: the homes on a postcode, then the home's bins."),
    # Broxbourne: the council's own form, asked directly (~2s). The library's browser takes 15, and is the fallback.
    "E07000095": AdapterSpec(
        module="BinBotBroxbourneDirect", gss_code="E07000095", name="Broxbourne",
        url="https://www.broxbourne.gov.uk/bin-collection-date",
        needs_uprn=True, needs_postcode=True, requires=frozenset({"uprn"}),
        note="The council's form, no browser: postcode, address, dates."),
    "E08000009": AdapterSpec(
        module="BinBotTrafford", gss_code="E08000009", name="Trafford",
        url="https://apps.trafford.gov.uk/bincollections/",
        needs_postcode=True, needs_house_number=True, requires=frozenset({"postcode"}),
        note="The council's page says which of ten printed calendars a home is on; we know their pattern."),
}


def audit() -> list[str]:
    """Codes that don't exist, or that two modules both claim (one silently loses)."""
    data = library_input()
    geo = json.loads((_input_json_path().parent.parent / "Local_Authority_Boundaries.geojson")
                     .read_text())
    real = {f["properties"]["LAD24CD"] for f in geo["features"]}
    claims: dict[str, list[str]] = {}
    for module, v in data.items():
        gss = _gss(module, v)
        if gss:
            claims.setdefault(gss, []).append(module)
    issues = [f"{m}: {g} is not a current council code" for g, ms in claims.items()
              if g not in real for m in ms]
    issues += [f"{g}: claimed by {ms}" for g, ms in claims.items() if len(ms) > 1]
    return issues


_NOISE = re.compile(r"\b(london|royal|borough|city|county|district|metropolitan|council|"
                    r"of|the|and|dc|bc|cc|mbc)\b")


def _norm(name: str) -> str:
    """'Royal Borough of Kingston upon Thames' / 'KingstonUponThamesCouncil' -> 'kingstonuponthames'."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).lower().replace("&", " and ")
    return re.sub(r"[^a-z]", "", _NOISE.sub(" ", spaced))


@lru_cache
def _by_name() -> dict[str, AdapterSpec]:
    data = library_input()
    out: dict[str, AdapterSpec] = {}
    for module, v in data.items():
        spec = _spec(module, v, v.get("LAD24CD") or MISSING_LAD.get(module, ""))
        if spec.needs_council_id:
            continue
        for n in (module, v.get("wiki_name", "")):
            if n and _norm(n):
                out.setdefault(_norm(n), spec)
    return out


@lru_cache
def _alternates() -> dict[str, list[AdapterSpec]]:
    """Every other module that claims a council (input.json's own code, before LAD_FIX):
    Ealing's deprecated module, Eden's for Westmorland and Furness. Second chances."""
    data = library_input()
    out: dict[str, list[AdapterSpec]] = {}
    for module, v in data.items():
        for gss in {_gss(module, v), v.get("LAD24CD") or MISSING_LAD.get(module)} - {None}:
            spec = _spec(module, v, gss)
            if not spec.needs_council_id:
                out.setdefault(gss, []).append(spec)
    return out


# Councils where our own scraper beats the library's, so it's tried first.
# Cotswold, Forest of Dean, Gloucester, Somerset, Waltham Forest, Broxbourne: no browser. Shropshire: its new site
CUSTOM_FIRST = {"E07000079", "E07000080", "E07000081", "E06000066", "E09000031", "E06000051", "E07000095"}

# Library entries tagged with another council's code: never a second chance for that council.
# GosportBoroughCouncil's input.json entry carries Stroud's code (E07000082); it asks Gosport's
# contractor's API and can't know Stroud's rounds.
NOT_ALTERNATES = {"E07000082": {"GosportBoroughCouncil"}}


# Councils whose bin-day page sits behind a bot check (Cloudflare's "security verification",
# reCAPTCHA) or otherwise refuses automated visits. We don't try to get past those. Residents
# there look their days up on the council's own page (the link below) and type them in once;
# the rest of their postcode then gets them (signup.copy_neighbour_manual). Checked from our
# server on the date shown; take a council out when it lets us in (or gives us a feed).
BLOCKED: dict[str, str] = {
    "E07000225": "https://www.chichester.gov.uk/checkyourbinday",  # Chichester, 2026-11
    "E07000106": "https://www.canterbury.gov.uk",  # Canterbury, 2026-11
    "E07000136": "https://www.boston.gov.uk/findwastecollections",  # Boston, 2026-11-12
    "E07000137": "https://www.e-lindsey.gov.uk/mywastecollections",  # East Lindsey, 2026-11-12
    "S12000011": "https://eastrenfrewshire.gov.uk/bin-days",  # East Renfrewshire, 2026-11-12
    "E07000145": "https://myaccount.great-yarmouth.gov.uk/article/6456/Find-my-waste-collection-days",  # Great Yarmouth, 2026-11-12
    "E06000004": "https://www.stockton.gov.uk/bin-collection-days",  # Stockton-on-Tees, 2026-11-12
    "E06000006": "https://webapp.halton.gov.uk/PublicWebForms/WasteServiceSearchv1.aspx#collections",  # Halton (reCAPTCHA), 2026-11
    "E06000060": "https://www.buckinghamshire.gov.uk/waste-and-recycling/find-out-when-its-your-bin-collection/",  # Buckinghamshire (its form now needs a reCAPTCHA token), 2026-12-21
    "E06000037": "https://www.westberks.gov.uk/binday",  # West Berkshire (Cloudflare check since Nov 2026), 2026-12-22
    "E09000010": "https://www.enfield.gov.uk/services/rubbish-and-recycling/find-my-collection-day",  # Enfield (Cloudflare check; the library got in by posing as an ordinary browser), 2026-12-22
    # These check that a person is there before they show anything:
    "E08000037": "https://www.gateshead.gov.uk/article/3150/Bin-collection-day-checker",  # Gateshead, 2026-12-23
    "E08000024": "https://www.sunderland.gov.uk/article/12142/Find-your-bin-collection-day",  # Sunderland, 2026-12-23
    "E07000123": "https://selfservice.preston.gov.uk/service/Forms/FindMyNearest.aspx?Service=bins",  # Preston (asks our server to type the text in a picture), 2026-12-23
    "E08000030": "https://cag.walsall.gov.uk/BinCollections",  # Walsall, 2026-12-23
}


def candidates(gss_code: str, name: str | None = None) -> list[AdapterSpec]:
    """Scrapers to try for a council, best first: the primary library module (or ours, for
    CUSTOM_FIRST councils), then the other, then any other module that serves it. Fetching
    walks this list until one works."""
    first = spec_for(gss_code, name)
    out = [first] if first else []
    if gss_code in CUSTOM_FIRST and gss_code in CUSTOM:
        out.insert(0, CUSTOM[gss_code])
    for spec in [CUSTOM.get(gss_code), *_alternates().get(gss_code, [])]:
        if spec and spec.module in NOT_ALTERNATES.get(gss_code, set()):
            continue
        if spec and spec.module not in {s.module for s in out}:
            out.append(spec)
    return out


def spec_for(gss_code: str, name: str | None = None) -> AdapterSpec | None:
    """By GSS code; failing that, by council name (postcodes.io district name) so a module
    whose input.json entry lacks or has a stale LAD code still gets used."""
    spec = load_specs().get(gss_code)
    if spec is None and name:
        spec = _by_name().get(_norm(name))
    return spec


def coverage() -> dict:
    specs = load_specs()
    return {
        "library_version": library_version(),
        "councils": len(specs),
        "need_browser": sum(1 for s in specs.values() if s.needs_browser),
        "need_uprn": sum(1 for s in specs.values() if s.needs_uprn),
    }
