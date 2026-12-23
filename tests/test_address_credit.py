"""We hear that paid address searches are running out while there's still time to buy more
(services/address_credit.py). No network."""
import json

import httpx
import pytest

from app.core.config import get_settings
from app.services import address_credit, jobs


@pytest.fixture
def ideal(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "ideal_postcodes_api_key", "ak_secret")
    monkeypatch.setattr(s, "ideal_postcodes_management_key", "uk_secret")
    state = {"left": 1100, "days": [12, 180, 40], "status": 200, "asked": []}

    def get(url, params=None, headers=None, timeout=None):
        state["asked"].append((url, params, headers))
        if isinstance(state["status"], Exception):
            raise state["status"]
        body = {"lookups_remaining": state["left"]} if url.endswith("/details") else {
            "dailyCount": [{"date": "2026-12-22T00:00:00.000Z", "count": n} for n in state["days"]]}
        return httpx.Response(state["status"], json={"result": body, "code": 2000}, request=httpx.Request("GET", url))

    monkeypatch.setattr(address_credit.httpx, "get", get)
    return state


def _open(db):
    return [(r.scope_id, r.diff["needs"], r.diff["lines"][0]) for r in jobs.open_jobs(db, "credit")]


def test_enough_left_says_nothing(db, ideal):
    assert address_credit.check(db) == {"left": 1100, "busiest": 180}
    assert _open(db) == []
    (details, _, headers), (usage, week, _) = ideal["asked"]
    assert details.endswith("/ak_secret/details") and usage.endswith("/ak_secret/usage")
    assert headers == {"Authorization": "Bearer uk_secret"} and week["end"] - week["start"] == 7 * 86_400_000


def test_less_than_three_busy_days_needs_adnan_until_theres_more(db, ideal):
    ideal["left"] = 539
    address_credit.check(db)
    [(key, needs, line)] = _open(db)
    assert (key, needs) == ("credit:ideal", "adnan") and "About 500 left" in line and "used 180" in line
    ideal["left"] = 531
    address_credit.check(db)
    [job] = jobs.open_jobs(db, "credit")
    assert job.diff["times"] == 1  # the same news isn't told again
    ideal["left"] = 1600
    address_credit.check(db)
    assert _open(db) == []


def test_after_a_quiet_week_a_hundred_is_still_too_few(db, ideal):
    ideal.update(left=99, days=[])
    address_credit.check(db)
    assert "About 50 left" in _open(db)[0][2]
    ideal["left"] = 0
    address_credit.check(db)
    assert _open(db)[0][2].startswith("None left")


def test_a_refused_key_is_said_and_no_key_is_ever_shown(db, ideal, caplog):
    ideal["status"] = 401
    address_credit.check(db)
    [job] = jobs.open_jobs(db, "credit")
    assert job.scope_id == "credit:unseen" and job.diff["needs"] == "adnan"
    assert "secret" not in caplog.text + json.dumps(job.diff)
    ideal["status"] = 200
    address_credit.check(db)
    assert _open(db) == []


@pytest.mark.parametrize("trouble", [httpx.ReadTimeout("slow"), 503])
def test_their_outage_neither_raises_nor_clears_a_job(db, ideal, trouble):
    ideal["left"] = 20
    address_credit.check(db)
    before = _open(db)
    ideal["status"] = trouble
    address_credit.check(db)
    assert before and _open(db) == before


def test_off_without_the_management_key(db, ideal, monkeypatch):
    monkeypatch.setattr(get_settings(), "ideal_postcodes_management_key", "")
    assert address_credit.check(db) == {} and ideal["asked"] == []
