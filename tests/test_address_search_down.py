"""On 23 Dec 2026 Ordnance Survey refused every address search from 4:48am. People couldn't finish joining,
Adnan was tagged again and again, and all it said was "429 Too Many Requests". Now it's one job that says
why, and it comes off by itself."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.services import geo, jobs, schedule
from tests.test_fallbacks import _Resp
from tests.test_inbox import slack  # noqa: F401

OUT = {"fault": {"faultstring": "Free Trial allowance exceeded", "detail": {"errorcode": "TooManyRequests"}}}
OK = {"results": [{"DPA": {"UPRN": 1, "BUILDING_NUMBER": "92", "ADDRESS": "92, X ROAD, E8 3PB"}}]}


@pytest.fixture
def service(monkeypatch):
    """The address service, answering whatever .says holds."""
    it = SimpleNamespace(says=_Resp(200, OK), asked=[])

    def get(url, params=None, **kw):
        it.asked.append(params.get("postcode", url))
        return it.says

    settings = SimpleNamespace(demo_mode=False, address_provider="os_places", address_fallback="ideal_postcodes",
                               os_places_api_key="sekret", ideal_postcodes_api_key="", os_places_per_minute=45)
    monkeypatch.setattr(geo.httpx, "get", get)
    monkeypatch.setattr(geo, "get_settings", lambda: settings)
    geo._cache.clear(), geo._os_calls.clear()
    yield it
    geo._cache.clear(), geo._os_calls.clear()


def _open(db):
    db.expire_all()
    return jobs.open_jobs(db, "addresses")


def test_being_turned_away_is_one_job_that_says_why(service, db, slack):  # noqa: F811
    service.says = _Resp(429, OUT)
    for pc in ("W4 1AA", "GL7 1AA", "W4 1AB"):
        assert geo.lookup_addresses(pc) == []
    [job] = _open(db)
    assert job.diff["title"] == "Address search is failing" and job.diff["who"] == ["W4", "GL7"] and job.diff["needs"] == "adnan"
    [line] = job.diff["lines"]
    assert 'Ordnance Survey says "429 Free Trial allowance exceeded".' in line and jobs.ADDRESS_HELP in line
    assert "1AA" not in str(job.diff)  # only the district
    assert slack.posts == []  # it's on the board, and he's told once from there


@pytest.mark.parametrize("status,body,needs", [
    (401, {"error": {"statuscode": 401, "message": "Missing or unsupported API key provided."}}, "adnan"),
    (402, {"code": 4020, "message": "Key balance depleted"}, "adnan"),
    (503, {}, "claude"), (500, ["not what we expected"], "claude"),
])
def test_only_our_account_needs_adnan(service, db, status, body, needs):
    service.says = _Resp(status, body)
    assert geo.lookup_addresses("E8 3PB") == []
    [job] = _open(db)
    assert job.diff["needs"] == needs and str(status) in job.diff["raw"]


def test_it_comes_off_by_itself(service, db, monkeypatch):
    service.says = _Resp(429, OUT)
    geo.lookup_addresses("W4 1AA")
    service.asked.clear()
    jobs.addresses_mended(db)
    assert service.asked == [] and _open(db)  # it failed a moment ago
    monkeypatch.setattr(jobs, "ASK_AGAIN", timedelta(0))
    jobs.addresses_mended(db)
    assert service.asked == ["SW1A 1AA"] and _open(db)
    service.says = _Resp(200, OK)
    jobs.addresses_mended(db)
    assert _open(db) == []
    jobs.addresses_mended(db)
    assert len(service.asked) == 2  # nothing's asked while nothing's wrong


def test_a_fallback_that_answers_is_enough(service, monkeypatch):
    service.says = _Resp(429, OUT)
    monkeypatch.setitem(geo._PROVIDERS, "ideal_postcodes", lambda s, pc: [geo.AddressHit("1", "92 X Road", "92")])
    assert geo.address_search_says() == ""


def test_our_key_never_gets_out(service, db):
    service.says = _Resp(403, {"error": {"message": "Key sekret isn't for this"}})
    geo.lookup_addresses("E8 3PB")
    [job] = _open(db)
    assert "sekret" not in str(job.diff) and "Key *** isn't for this" in job.diff["lines"][0]


def test_the_job_names_whoever_turned_us_away(service, db):
    geo.get_settings().address_provider, geo.get_settings().ideal_postcodes_api_key = "ideal_postcodes", "ak_x"
    service.says = _Resp(402, {"code": 4020, "message": "Key balance depleted"})
    assert geo.lookup_addresses("E8 3PB") == []
    [job] = _open(db)
    assert 'Ideal Postcodes says "402 Key balance depleted".' in job.diff["lines"][0]
    assert "Ordnance" not in job.diff["lines"][0] and job.diff["needs"] == "adnan"


def test_councils_held_up_by_it_arent_jobs_of_their_own(service, db, monkeypatch):
    """23 Dec: Falkirk, Cornwall, Adur and two more were on the board as failing lookups. Nothing was wrong
    with any of them."""
    council = schedule.get_or_create_council(db, "S12000014", "Falkirk")
    jobs.lookup_failed(db, council, "FK5", "adapter needs uprn")
    assert [j.scope_id for j in jobs.open_jobs(db, "lookup")] == ["lookup:S12000014"]
    service.says = _Resp(429, OUT)
    geo.lookup_addresses("FK5 1AA")
    other = schedule.get_or_create_council(db, "E06000052", "Cornwall")
    jobs.lookup_failed(db, other, "PL30", "adapter needs uprn")
    jobs.lookup_failed(db, other, "PL30", "website is down")  # this one's its own trouble
    db.expire_all()
    assert {j.scope_id for j in jobs.open_jobs(db, "lookup")} == {"lookup:S12000014", "lookup:E06000052"}
    service.says = _Resp(200, OK)
    monkeypatch.setattr(jobs, "ASK_AGAIN", timedelta(0))
    jobs.addresses_mended(db)
    db.expire_all()
    assert [j.scope_id for j in jobs.open_jobs(db)] == ["lookup:E06000052"]


def test_using_up_the_minute_says_so(service, db, monkeypatch):
    monkeypatch.setattr(geo, "os_slot", lambda wait=3.0: False)
    assert geo.lookup_addresses("E8 3PB") == [] and service.asked == []
    [job] = _open(db)
    assert "used up this minute's lookups" in job.diff["lines"][0] and job.diff["needs"] == "adnan"


def test_in_production_the_job_never_holds_up_a_sign_up(monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "get_settings", lambda: SimpleNamespace(demo_mode=False))
    monkeypatch.setattr(jobs.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: started.append(kw["args"])))
    jobs.address_search_failed("E8 3PB", ["os_places: 429"], True)
    assert started == [(["os_places: 429"], True, "E8")]
