"""24 Dec 2026: two people joined from a council whose lookup was down, and nobody looked for their days or
said so (services/no_days.py)."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import (
    BinCategory,
    ChangeLog,
    Council,
    Outbox,
    Property,
    User,
    UserBinSetting,
    UserStatus,
)
from app.services import jobs, no_days, typed
from app.services.retention import delete_account
from tests.test_inbox import slack  # noqa: F401
from tests.test_jobs import wakes  # noqa: F401
from tests.test_own_days import down, waiting  # noqa: F401

TAG = "<@U0C2FMB5RHD>"


@pytest.fixture
def council(db):
    c = Council(gss_code="E07000207", name="Elmbridge")
    db.add(c)
    db.commit()
    return c


def join(db, council, n, typed_in=False, ago=0, source="manual"):
    """Somebody switched on so many minutes ago whose council gave us nothing."""
    p = Property(postcode="KT7 0AA", address_line="1, ELM ROAD, KT7 0AA", round_key=f"home:{n}", council_id=council.id)
    db.add(p)
    db.flush()
    u = User(phone_e164=f"+44770090{n}", property_id=p.id, status=UserStatus.active, referral_code=f"r{n}", lookup_source=source)
    if typed_in:
        u.bin_settings.append(UserBinSetting(label="General waste", category=BinCategory.general,
                                             override_rule={"days": ["TUE"], "frequency": "weekly", "anchor": None, "moves": {}}))
    db.add_all([u, Outbox(to_phone=u.phone_e164, body="Hi", kind="welcome", provider="stub", created_at=datetime.now(UTC) - timedelta(minutes=ago))])
    db.commit()
    return u


def at(minutes=0):
    return datetime.now(UTC) + timedelta(minutes=minutes)


def days(db):
    db.expire_all()
    return jobs.open_jobs(db, "days")


def tags(slack):  # noqa: F811
    return [p for p in slack.posts if TAG in p["text"]]


def test_two_from_one_council_are_one_tag_and_one_search(db, slack, wakes, council):  # noqa: F811
    join(db, council, 1111), join(db, council, 2222, typed_in=True)
    assert no_days.watch(db, at()) == 2 and slack.posts == [] and wakes.sent == []  # they may be telling us now
    no_days.watch(db, at(3)), no_days.watch(db, at(4))
    [post] = slack.posts
    assert TAG in post["text"] and "Elmbridge: 2 people have" in post["text"] and "https://emaps.elmbridge.gov.uk/" in post["text"]
    assert "…1111 · Elm Road, KT7 · no days yet" in post["text"] and "…2222 · Elm Road, KT7 · typed their days in" in post["text"]
    assert "+44" not in post["text"] and "KT7 0AA" not in post["text"]
    [(_, kw)] = wakes.sent
    assert kw["json"]["text"] == f"No bin days:\nElmbridge https://slack.test/{post['ts']}"


def test_the_next_person_goes_in_the_same_thread_without_another_search(db, slack, wakes, council):  # noqa: F811
    join(db, council, 1111)
    no_days.watch(db, at()), no_days.watch(db, at(3))
    join(db, council, 2222)
    no_days.watch(db, at(60)), no_days.watch(db, at(63))
    first, second = tags(slack)
    assert second["thread_ts"] == first["ts"] and second["reply_broadcast"] and "…1111" not in second["text"]
    assert "Claude will look" in first["text"] and "Claude will look" not in second["text"] and len(wakes.sent) == 1
    join(db, council, 3333, ago=-60 * 25)
    no_days.watch(db, at(60 * 25)), no_days.watch(db, at(60 * 25 + 3))
    assert len(tags(slack)) == 3 and len(wakes.sent) == 2  # a day on, it's worth another look


def test_councils_that_go_down_together_share_a_run(db, slack, wakes, council):  # noqa: F811
    others = [Council(gss_code=f"E0{i}", name=f"Council {i}") for i in range(3)]
    db.add_all(others)
    db.commit()
    join(db, council, 1111)
    no_days.watch(db, at()), no_days.watch(db, at(3))
    for i, c in enumerate(others):
        join(db, c, 2220 + i)
    no_days.watch(db, at(4)), no_days.watch(db, at(7))
    assert len(tags(slack)) == 4 and len(wakes.sent) == 1  # he hears at once
    no_days.watch(db, at(24)), no_days.watch(db, at(25))
    assert len(wakes.sent) == 2 and wakes.sent[1][1]["json"]["text"].count("Council") == 3


def test_days_that_come_or_are_confirmed_close_it(db, slack, wakes, council):  # noqa: F811
    a, b = join(db, council, 1111), join(db, council, 2222, typed_in=True)
    no_days.watch(db, at()), no_days.watch(db, at(3))
    typed.checked(db, b)
    no_days.watch(db, at(4))
    assert [r.diff["who"] for r in days(db)] == [["…1111 · Elm Road, KT7 · no days yet"]]
    a.bin_settings.append(UserBinSetting(label="Food", category=BinCategory.food, override_rule={"days": ["WED"], "frequency": "weekly"}))
    db.commit()
    no_days.watch(db, at(5))
    assert "typed their days in" in days(db)[0].diff["who"][0] and len(tags(slack)) == 1  # he knows about them
    typed.checked(db, a)
    no_days.watch(db, at(6))
    assert days(db) == []


@pytest.mark.parametrize("how", ["the council's map", "joined long ago", "stopped"])
def test_who_isnt_on_it(db, slack, wakes, council, how):  # noqa: F811
    u = join(db, council, 1111, typed_in=True, ago=180 if how == "joined long ago" else 0, source="map" if "map" in how else "manual")
    if how == "stopped":
        u.status = UserStatus.stopped
        db.commit()
    assert no_days.watch(db, at()) == 0 and days(db) == []


def test_at_night_its_kept_for_the_morning(db, slack, wakes, council, monkeypatch):  # noqa: F811
    noon = jobs._london()
    monkeypatch.setattr(jobs, "_london", lambda at=None: noon.replace(hour=2))
    join(db, council, 1111)
    no_days.watch(db, at()), no_days.watch(db, at(3))
    assert len(days(db)) == 1 and slack.posts == [] and wakes.sent == []
    monkeypatch.setattr(jobs, "_london", lambda at=None: noon.replace(hour=7))
    no_days.watch(db, at(300))
    assert len(tags(slack)) == 1 and len(wakes.sent) == 1


def test_he_is_told_when_claude_has_something_for_him(db, slack, wakes, council, monkeypatch):  # noqa: F811
    join(db, council, 1111)
    no_days.watch(db, at()), no_days.watch(db, at(3))
    thread = slack.posts[0]["ts"]
    later = {"ts": str(at(10).timestamp()), "thread_ts": thread, "user": "UADNAN"}
    slack.history[later["ts"]] = {**later, "text": "Nothing found: no calendars on its site."}
    no_days.watch(db, at(11))
    assert len(tags(slack)) == 1
    slack.history[later["ts"]] = {**later, "text": "*For Adnan*: …1111 is a Tuesday."}
    no_days.watch(db, at(12)), no_days.watch(db, at(13))
    assert len(tags(slack)) == 2 and tags(slack)[1]["thread_ts"] == thread


def test_a_start_that_fails_is_tried_again_and_never_without_saying_what_for(db, slack, wakes, council):  # noqa: F811
    wakes.status = 400
    join(db, council, 1111)
    for m in (0, 3, 4):
        no_days.watch(db, at(m))
    assert len(wakes.sent) == 1 and wakes.sent[0][1]["json"]
    wakes.status = 200
    no_days.watch(db, at(9)), no_days.watch(db, at(10))
    assert len(wakes.sent) == 2


def test_no_search_is_promised_when_claude_cant_be_started(db, slack, wakes, council, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "claude_fire_token", "")
    join(db, council, 1111)
    no_days.watch(db, at()), no_days.watch(db, at(3))
    assert len(tags(slack)) == 1 and "Claude will" not in slack.posts[0]["text"] and wakes.sent == []


def test_the_board_says_it_once_and_deleting_an_account_clears_it(db, slack, council):  # noqa: F811
    u = join(db, council, 1111, typed_in=True)
    uid = u.id
    no_days.watch(db, at())
    typed.check(db), jobs.run_dry(db)
    assert [r.scope_id for r in jobs.open_jobs(db)] == ["days:E07000207"]
    delete_account(db, u)
    db.commit()
    db.expire_all()
    assert all(uid not in str(r.diff) and "1111" not in str(r.diff) for r in db.scalars(select(ChangeLog)))


def test_somebody_really_joining_while_their_council_is_down(client, db, down):  # noqa: F811
    waiting(client, db)
    assert no_days.watch(db) == 1 and days(db)[0].diff["who"][0].endswith("no days yet")
