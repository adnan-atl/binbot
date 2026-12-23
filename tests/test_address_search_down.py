"""On 23 Dec 2026 Ordnance Survey refused every address search from 4:48am. People couldn't finish joining,
Adnan was tagged again and again, and all it said was "429 Too Many Requests". Now it's one job that says
why, and it comes off by itself."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.services import geo, jobs
from tests.test_fallbacks import _Resp
from tests.test_inbox import slack  # noqa: F401

OUT = {"fault": {"faultstring": "Rate limit quota violation. Quota limit exceeded. Identifier : sekret",
                 "detail": {"errorcode": "policies.ratelimit.QuotaViolation"}}}
OK = {"results": [{"DPA": {"UPRN": 1, "BUILDING_NUMBER": "92", "ADDRESS": "92, X ROAD, E8 3PB"}}]}


@pytest.fixture
def service(monkeypatch):
    """The address service, answering whatever .says holds."""
    it = SimpleNamespace(says=_Resp(200, OK), asked=[])

    def get(url, params=None, **kw):
        it.asked.append(params["postcode"])
        return it.says

    settings = SimpleNamespace(demo_mode=False, address_provider="os_places", address_fallback="ideal_postcodes",
                               os_places_api_key="sekret", ideal_postcodes_api_key="", os_places_per_minute=45)
    monkeypatch.setattr(geo.httpx, "get", get)
    monkeypatch.setattr(geo, "get_settings", lambda: settings)
    monkeypatch.setattr(geo, "_refused_at", float("-inf"))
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
    assert "429 Rate limit quota violation" in job.diff["lines"][0] and "osdatahub.os.uk" in job.diff["lines"][0]
    assert "sekret" not in str(job.diff) and "1AA" not in str(job.diff)  # not our key, and only the district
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


def test_background_lookups_stay_off_a_service_thats_turned_us_away(service):
    service.says = _Resp(429, OUT)
    geo.lookup_addresses("W4 1AA")
    service.says = _Resp(200, OK)
    assert geo.lookup_addresses("W4 1AB", paid_ok=False) == [] and service.asked == ["W4 1AA"]
    assert geo.lookup_addresses("W4 1AC")[0].uprn == "1"  # somebody joining always gets a try


def test_using_up_the_minute_says_so(service, db, monkeypatch):
    monkeypatch.setattr(geo, "os_slot", lambda background=False, wait=3.0: False)
    assert geo.lookup_addresses("E8 3PB") == [] and service.asked == []
    [job] = _open(db)
    assert "used up this minute's lookups" in job.diff["lines"][0] and job.diff["needs"] == "adnan"


def test_in_production_the_job_never_holds_up_a_sign_up(monkeypatch):
    started = []
    monkeypatch.setattr(jobs, "get_settings", lambda: SimpleNamespace(demo_mode=False))
    monkeypatch.setattr(jobs.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: started.append(kw["args"])))
    jobs.address_search_failed("E8 3PB", ["os_places: 429"], True)
    assert started == [(["os_places: 429"], True, "E8")]
