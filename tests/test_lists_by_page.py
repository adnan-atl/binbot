"""Street lists that go out with nobody looking: only when every date agrees with the council's own
Christmas page (Adnan's rule, 22 Dec 2026). What doesn't agree is held, becomes a job, and goes the
moment it does agree."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.models import ChangeLog, CollectionEvent, Outbox, User
from app.services import holidays, jobs, put_right, schedule, xmas_check as C, xmas_lists as X
from app.services.demo import demo_postcode
from tests.test_inbox import _on, react, say, slack  # noqa: F401
from tests.test_xmas_lists import TODAY, _round, family, xmas  # noqa: F401

GSS = demo_postcode("E8 3PB").gss_code
MOVED = {"recycling": "1209 1223 0107 0120 0203", "general": "1217 1231 0114 0128"}  # Thursdays; Wednesdays, a day late in January
PAGE = {"code": GSS, "council": "Hackney", "checked": "2026-12-22, hackney.gov.uk/christmas",
        "moves": {"2026-12-25": "2026-12-28", "2027-01-06": "2027-01-07"}}
NOON = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


def _d(mmdd):
    return date(2026 if mmdd[:2] in ("11", "12") else 2027, int(mmdd[:2]), int(mmdd[2:]))


@pytest.fixture(autouse=True)
def strangers(monkeypatch):
    """A council we know nothing about: not its calendar's habits, not its page."""
    monkeypatch.setattr(X, "SHOWS_CHRISTMAS", set())
    monkeypatch.setattr(X, "CHECKED", set())


def _calendar(monkeypatch, dates=MOVED):
    names = {"recycling": "Blue bin", "general": "Black bin", "garden": "Garden waste"}
    bins = {k: {_d(x) for x in v.split()} for k, v in dates.items()}
    days = {}
    for kind, ds in bins.items():
        for d in ds:
            if d >= TODAY:
                days.setdefault(d, []).append({"label": names[kind], "category": kind, "colour": None})
    monkeypatch.setattr(X, "own_days", lambda db, user: dict(sorted(days.items())))
    monkeypatch.setattr(C, "bins_of", lambda db, user: [C.Bin(names[k], k, set(ds)) for k, ds in bins.items()])


def _page(monkeypatch, entry=PAGE):
    real = dict(holidays._table())
    monkeypatch.setattr(holidays, "_table", lambda: {**real, GSS: entry} if entry else real)


def _sent(db, *kinds):
    db.expire_all()
    return [o.body for o in db.scalars(select(Outbox).where(Outbox.kind.in_(kinds)).order_by(Outbox.created_at))]


def _row(db):
    db.expire_all()
    return db.scalar(select(ChangeLog).where(ChangeLog.kind == X.GOT))


def _joined(db, at, inbound=None):
    db.expire_all()
    for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == X.GOT)):
        r.detected_at = at
    for u in db.scalars(select(User)):
        u.last_inbound_at = inbound or at
    db.commit()


def _due(db):
    return X.send_due(db, datetime.now(timezone.utc) + timedelta(minutes=6))


def test_a_list_that_agrees_goes_5_minutes_after_sign_up_with_nobody_looking(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch), _page(monkeypatch)
    _on(client)
    assert _sent(db, "xmas_list") == [] and _due(db) == 1
    intro, bins = _sent(db, "xmas_list")
    assert intro.startswith("I've written down the whole road's Christmas bins.")
    assert bins.splitlines()[:4] == ["*Elm Road bins over Christmas*", "Wed 23 Dec: \u267B\uFE0F Blue bin",
                                     "Thu 31 Dec: \U0001F5D1\uFE0F Black bin", "Thu 7 Jan: \u267B\uFE0F Blue bin"] or "Thu 7 Jan" in bins
    assert len(_sent(db, "xmas_family")) == 1
    assert _row(db).diff == {"list": "sent", "how": "page"} and slack.posts == [] and jobs.open_jobs(db) == []


def _answered(db, client, slack, at):
    """They asked something, and a tick answered it at `at`."""
    react(slack.human_reply(slack.posts[-1]["ts"], "Hackney does."))
    db.expire_all()
    for o in db.scalars(select(Outbox).where(Outbox.kind == "team_reply")):
        o.created_at = at
    db.commit()


def test_a_list_waits_until_theyve_had_their_answer_and_a_quiet_half_hour(client, db, slack, xmas, monkeypatch):
    """23 Dec 2026: the family question landed 11 seconds after our answer, in the middle of a conversation."""
    _calendar(monkeypatch), _page(monkeypatch)
    _on(client)
    say(client, "do you do bulky waste?")
    now, sent = datetime.now(timezone.utc), lambda: _sent(db, "xmas_list", "xmas_family")
    assert X.send_due(db, now + timedelta(minutes=6)) == 0 and sent() == []
    _answered(db, client, slack, now + timedelta(minutes=7))
    assert X.send_due(db, now + timedelta(minutes=8)) == 0 and sent() == []
    assert X.send_due(db, now + timedelta(minutes=38)) == 1 and len(sent()) == 3


def test_a_held_list_doesnt_interrupt_either(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch)
    _on(client)
    _joined(db, NOON)
    say(client, "do you do bulky waste?")
    jobs.add_page(db, PAGE)
    assert X.release(db, NOON + timedelta(minutes=10)) == {"sent": 0, "held": 1, "gave_up": 0}
    assert X.release(db, NOON + timedelta(hours=23, minutes=20))["gave_up"] == 0  # nor at the last minute
    _answered(db, client, slack, NOON + timedelta(minutes=15))
    assert X.release(db, NOON + timedelta(minutes=20))["sent"] == 0
    assert X.release(db, NOON + timedelta(minutes=50))["sent"] == 1


def test_a_council_that_only_publishes_the_next_date_says_so_far(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch, {"recycling": "1223", "general": "1231"}), _page(monkeypatch)
    _on(client), _due(db)
    assert _sent(db, "xmas_list")[1].startswith("*Elm Road bins over Christmas, so far*")


def test_a_list_leaves_off_the_days_that_could_be_short_of_a_bin(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch, {"recycling": "1228", "general": "1228", "garden": "0104"})
    _page(monkeypatch, {**PAGE, "categories": {"garden": {}}})
    _on(client), _due(db)
    said = _sent(db, "xmas_list")[1]
    assert "Mon 28 Dec: " in said and "4 Jan" not in said  # the other two could go out that day as well


def test_a_list_with_no_whole_day_in_it_is_held_and_says_why(client, db, slack, xmas, monkeypatch):
    """23 Dec 2026, Cornwall: "Thu 31 Dec: Recycling bin", and food went that day too."""
    monkeypatch.setattr(X, "_today", lambda: _d("1223"))
    _calendar(monkeypatch, {"recycling": "1231", "general": "1223"})
    _page(monkeypatch, {**PAGE, "moves": {"2026-12-25": "2026-12-28", "2026-12-30": "2026-12-31"}})
    monkeypatch.setattr(X, "SHOWS_CHRISTMAS", {GSS})
    _on(client)
    assert _row(db).diff["list"] == "held" and _due(db) == 0
    assert _row(db).diff["why"] == ["Not every bin has its next date out yet: from Thu 31 Dec a day could be short of one."]


def test_a_page_nobody_has_read_holds_the_list_and_becomes_a_job(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch)
    _on(client)
    assert _row(db).diff["list"] == "held" and _due(db) == 0
    assert _sent(db, "xmas_list", "xmas_family") == []  # never the family question first
    _joined(db, NOON)
    assert X.release(db, NOON + timedelta(minutes=10))["held"] == 1
    [job] = jobs.open_jobs(db)
    assert job.scope_id == f"page:{GSS}" and job.diff["title"] == "Hackney: nobody has read its Christmas page"
    assert job.diff["who"] == ["\u20260123 \u00B7 Elm Road, E8"] and job.diff["needs"] == "claude"
    X.release(db, NOON + timedelta(minutes=15))
    assert len(jobs.open_jobs(db)) == 1 and job.diff["times"] == 1  # said once
    # Claude reads the page: the list goes, the job's gone
    assert jobs.add_page(db, PAGE) == ""
    assert jobs.open_jobs(db) == []
    assert X.release(db, NOON + timedelta(minutes=20)) == {"sent": 1, "held": 0, "gave_up": 0}
    assert len(_sent(db, "xmas_list")) == 2 and len(_sent(db, "xmas_family")) == 1
    assert X.release(db, NOON + timedelta(minutes=25))["sent"] == 0  # once


def test_a_calendar_that_disagrees_is_held_and_says_why(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch, {"general": "1204 1218 0101 0115 0129"})
    _page(monkeypatch, {**PAGE, "moves": {"2026-12-25": "2026-12-28", "2027-01-01": "2027-01-04"}})
    _on(client)
    _joined(db, NOON)
    X.release(db, NOON + timedelta(minutes=10))
    [job] = jobs.open_jobs(db)
    assert job.scope_id == f"list:{GSS}"
    assert job.diff["lines"][0] == "Black bin is down for Fri 1 Jan. The page moves that day to Mon 4 Jan."
    _calendar(monkeypatch, {"general": "1204 1218 0104 0115 0129"})  # the council puts it right
    assert X.release(db, NOON + timedelta(minutes=20))["sent"] == 1 and jobs.open_jobs(db) == []


def test_somebodys_copy_of_the_page_isnt_enough(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch), _page(monkeypatch, {**PAGE, "secondary": True})
    _on(client)
    assert _row(db).diff == {"list": "held", "why": ["We've only read somebody's copy of its Christmas page, not its own."]}


def test_nobody_is_woken_up_by_a_list(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch)
    _on(client)
    late = datetime(2026, 12, 22, 22, 40, tzinfo=timezone.utc)
    _joined(db, late)
    _page(monkeypatch)
    assert X.release(db, late + timedelta(minutes=20))["sent"] == 1  # they've only just signed up
    _row(db).diff = {"list": "held"}
    db.execute(delete(Outbox))  # as if it hadn't: nobody gets a second one
    db.commit()
    assert X.release(db, late + timedelta(hours=2)) == {"sent": 0, "held": 1, "gave_up": 0}
    assert X.release(db, datetime(2026, 12, 23, 8, 1, tzinfo=timezone.utc))["sent"] == 1


def test_a_list_that_never_agrees_lets_the_family_question_go_before_whatsapp_closes(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch)
    _on(client)
    _joined(db, NOON)
    assert X.release(db, NOON + timedelta(hours=8))["held"] == 1
    assert X.release(db, NOON + timedelta(hours=22))["held"] == 1  # 10 in the morning: two hours left
    assert X.release(db, NOON + timedelta(hours=22, minutes=50))["gave_up"] == 1
    assert _sent(db, "xmas_list") == [] and len(_sent(db, "xmas_family")) == 1
    assert _row(db).diff["list"] == "none"


def test_someone_who_told_us_their_own_days_isnt_kept_waiting(client, db, slack, xmas, monkeypatch):
    _calendar(monkeypatch), _page(monkeypatch)
    monkeypatch.setattr(C, "not_the_councils", lambda *a, **k: "They told us the day for Black bin themselves.")
    _on(client), _due(db)
    assert _sent(db, "xmas_list") == [] and len(_sent(db, "xmas_family")) == 1 and _row(db).diff["list"] == "none"


def test_a_deploy_gives_yesterdays_people_a_second_look(client, db, slack, xmas, monkeypatch):
    monkeypatch.setattr(X.get_settings(), "lists_by_page", False)
    monkeypatch.setattr(X, "confident", lambda *a: False)
    _calendar(monkeypatch)
    _on(client), _due(db)
    assert _row(db).diff == {"list": "none"} and len(_sent(db, "xmas_family")) == 1
    monkeypatch.setattr(X.get_settings(), "lists_by_page", True)
    _joined(db, NOON)
    _page(monkeypatch)
    assert X.second_look(db, NOON + timedelta(hours=1)) == 1 and _row(db).diff["list"] == "held"
    assert X.release(db, NOON + timedelta(hours=1))["sent"] == 1
    assert len(_sent(db, "xmas_list")) == 2 and len(_sent(db, "xmas_family")) == 1  # never asked twice
    assert X.second_look(db, NOON + timedelta(hours=2)) == 0


def test_a_card_still_waiting_for_a_tick_goes_by_itself_and_cant_go_twice(client, db, slack, xmas, monkeypatch):
    monkeypatch.setattr(X.get_settings(), "lists_by_page", False)
    _calendar(monkeypatch)
    _on(client)
    assert _row(db).diff == {"list": "waiting"}
    card = slack.posts[-1]
    monkeypatch.setattr(X.get_settings(), "lists_by_page", True)
    _joined(db, NOON)
    _page(monkeypatch)
    X.second_look(db, NOON + timedelta(hours=1)), X.release(db, NOON + timedelta(hours=1))
    assert len(_sent(db, "xmas_list")) == 2
    react(card["ts"])
    assert len(_sent(db, "xmas_list")) == 2


def test_a_page_nobody_has_read_waits_even_if_that_councils_calendar_is_usually_right(client, db, slack, xmas, monkeypatch):
    """Southampton, 22 Dec 2026: its calendar shows its changes, and nobody had read its page."""
    monkeypatch.setattr(X, "SHOWS_CHRISTMAS", {GSS})
    _calendar(monkeypatch), _page(monkeypatch, None)
    _on(client), _due(db)
    assert _row(db).diff["list"] == "held" and _sent(db, "xmas_list") == []


# ---- a relative's road -------------------------------------------------------------------------

def _green(page):
    """The family's road: Green bin on Thu 24 Dec, Sat 2 and Thu 14 Jan (test_xmas_lists._round)."""
    return {**PAGE, "bins": {"green": "general"}, **page}


def test_a_relatives_road_goes_straight_back_when_it_agrees(client, db, slack, family, monkeypatch):
    monkeypatch.setenv("LISTS_BY_PAGE", "true")
    monkeypatch.setattr(X.get_settings(), "lists_by_page", True)
    _round(db)
    _page(monkeypatch, _green({"moves": {"2026-12-25": "2026-12-24", "2027-01-01": "2027-01-02"}}))
    monkeypatch.setattr(C, "not_the_councils", lambda *a, **k: "")
    monkeypatch.setattr(C, "bins_on", lambda db, rk: [C.Bin("Green bin", "general", {_d(x) for x in "1224 0102 0108 0115".split()})])
    say(client, "E8 4QA")
    assert _sent(db, "xmas_list")[-1].startswith("*Mill Lane bins over Christmas*")


def test_a_relatives_road_that_cant_go_waits_two_hours_before_anyone_is_asked(client, db, slack, family, monkeypatch):
    monkeypatch.setattr(X.get_settings(), "lists_by_page", True)
    _round(db)
    say(client, "E8 4QA")
    db.expire_all()
    [held] = db.scalars(select(ChangeLog).where(ChangeLog.kind == X.FAMILY_HELD)).all()
    assert held.diff["road"] == "Mill Lane" and held.diff["where"] == "Mill Lane, E8"
    asked = len(slack.posts)
    held.detected_at = NOON
    db.commit()
    X.release(db, NOON + timedelta(minutes=30))
    assert len(slack.posts) == asked and {j.scope_id.split(":")[0] for j in jobs.open_jobs(db)} == {"page", "reply"}
    [job] = jobs.open_jobs(db, "reply")  # they were told "Give me a little while": Claude's on it meanwhile
    assert job.diff["title"] == "Waiting for a relative's bins" and job.diff["lines"] == ["For E8"]
    X.release(db, NOON + timedelta(hours=2, minutes=5))
    assert slack.posts[-1]["text"].startswith("*Not confirmed: bins for Mill Lane, E8 ")
    assert not any("relative" in w for j in jobs.open_jobs(db) for w in j.diff["who"])


def test_a_relatives_road_that_goes_later_is_answered(client, db, slack, family, monkeypatch):
    monkeypatch.setattr(X.get_settings(), "lists_by_page", True)
    _round(db)
    say(client, "E8 4QA")
    assert len(jobs.open_jobs(db, "reply")) == 1
    monkeypatch.setattr(X, "agrees", lambda *a, **k: C.Verdict(C.OK))
    X.release(db, NOON + timedelta(minutes=30))
    db.expire_all()
    assert _sent(db, "xmas_list")[-1].startswith("*Mill Lane bins over Christmas*") and jobs.open_jobs(db, "reply") == []


def test_a_relatives_road_answered_by_hand_isnt_sent_again(client, db, slack, family, monkeypatch):
    """23 Dec 2026, Swansea: the list was written in the thread and ticked. When its page went in and the
    dates agreed, the same road would have gone a second time."""
    monkeypatch.setattr(X.get_settings(), "lists_by_page", True)
    _round(db)
    say(client, "E8 4QA")
    db.expire_all()
    [held] = db.scalars(select(ChangeLog).where(ChangeLog.kind == X.FAMILY_HELD)).all()
    phone = db.get(User, held.scope_id).phone_e164
    held.detected_at = NOON
    db.add(Outbox(to_phone=phone, provider="stub", kind="team_reply", body="Which road is it?", created_at=NOON + timedelta(minutes=5)))
    db.commit()
    X.release(db, NOON + timedelta(minutes=10))
    db.expire_all()
    assert "done" not in held.diff  # any other reply leaves it waiting
    db.add(Outbox(to_phone=phone, provider="stub", kind="team_reply", body="Here you go.\n\n*Mill Lane bins over Christmas*\nSat 2 Jan: Green bin",
                  created_at=NOON + timedelta(minutes=20)))
    db.commit()
    monkeypatch.setattr(X, "agrees", lambda *a, **k: C.Verdict(C.OK))
    X.release(db, NOON + timedelta(minutes=30))
    db.expire_all()
    assert held.diff["done"] == "by hand" and _sent(db, "xmas_list") == []


# ---- putting a calendar right ------------------------------------------------------------------

def test_a_bin_the_page_says_isnt_collected_comes_off_and_so_does_its_reminder(client, db, monkeypatch):
    from app.models import BinCategory, CollectionEvent, Reminder, UserBinSetting
    from app.services import schedule
    from app.services.reminders import top_up_reminders

    uid = _on(client)
    db.expire_all()
    u, soon = db.get(User, uid), date.today() + timedelta(days=9)
    bt = schedule.get_or_create_bin_type(db, u.property.council, "Garden waste")
    db.add(UserBinSetting(user_id=uid, bin_type_id=bt.id, label="Garden waste", category=BinCategory.garden, enabled=True))
    db.add(CollectionEvent(round_key=u.property.round_key, bin_type_id=bt.id, date=soon))
    db.commit()
    top_up_reminders(db)
    booked = lambda: [b["label"] for r in db.scalars(select(Reminder).where(Reminder.collection_date == soon)) for b in r.bins]
    assert "Garden waste" in booked()
    stop = {"garden": {"paused": [date.today().isoformat(), (soon + timedelta(days=3)).isoformat()]}}
    monkeypatch.setattr(holidays, "CLOSED", ("2030-12-25", "2031-01-01"))  # an ordinary day, whenever this is run
    _page(monkeypatch, {**PAGE, "moves": {}, "categories": stop})
    assert put_right.put_changes_in(db) == 0  # its lookup may know better, unless we've seen that it doesn't
    _page(monkeypatch, {**PAGE, "moves": {}, "categories": stop, "lookup": ["garden"]})
    assert put_right.put_changes_in(db) == 1 and put_right.put_changes_in(db) == 0
    top_up_reminders(db)
    db.expire_all()
    assert "Garden waste" not in booked()
    assert not [o for o in db.scalars(select(Outbox)) if o.kind == "change"]  # nobody is told about a date they never had


def test_what_we_read_while_running_never_changes_a_date(db):
    assert jobs.add_page(db, PAGE) == ""
    assert holidays.council_moves(GSS, "general") == {} and holidays.pages(GSS) == []
    assert holidays.pages(GSS, jobs.read_pages(db))[0].moves("general")[0][date(2026, 12, 25)] == date(2026, 12, 28)
    assert jobs.add_page(db, {**PAGE, "moves": {"2026-12-28": "2026-12-29"}}).endswith("what happens to Christmas Day's bins.")


def test_a_relatives_road_short_of_a_weekly_bin_waits(client, db, slack, family, monkeypatch):
    """23 Dec 2026: "Thu 31 Dec: Recycling bin" went to somebody's family in Cornwall. Food goes every week there,
    and all its lookup gave was the next one, on Wed 23 Dec."""
    monkeypatch.setattr(X, "_today", lambda: _d("1223"))
    monkeypatch.setattr(X, "SHOWS_CHRISTMAS", {GSS})
    _page(monkeypatch, {**PAGE, "moves": {"2026-12-25": "2026-12-28", "2026-12-30": "2026-12-31"}})
    p = _round(db)
    db.execute(delete(CollectionEvent).where(CollectionEvent.round_key == p.round_key))
    for label, d in (("Food waste", "1223"), ("Blue bin", "1231")):
        bt = schedule.get_or_create_bin_type(db, p.council, label)
        db.add(CollectionEvent(round_key=p.round_key, bin_type_id=bt.id, date=_d(d)))
    db.commit()
    before = len(_sent(db, "xmas_list"))
    say(client, "E8 4QA")
    assert len(_sent(db, "xmas_list")) == before
    db.add(CollectionEvent(round_key=p.round_key, date=_d("1231"), bin_type_id=schedule.get_or_create_bin_type(
        db, p.council, "Food waste").id))
    db.commit()  # the council's next one is out
    X.release(db, NOON + timedelta(minutes=30))
    assert "Thu 31 Dec: " in _sent(db, "xmas_list")[-1] and " and " in _sent(db, "xmas_list")[-1].split("31 Dec")[1].splitlines()[0]
