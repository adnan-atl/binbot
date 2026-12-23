"""Christmas bin lists: the road's dates at the end of the welcome, and a family postcode answered
from Slack. This is the way it works with LISTS_BY_PAGE off: what can't be trusted waits for a ✅.
With it on, see test_lists_by_page.py."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import ChangeLog, CollectionEvent, InboxReply, Outbox, Snapshot, User
from app.services import geo, schedule, xmas_lists as X
from app.services import reminders as R
from tests.test_inbox import PHONE, _on, react, say, slack  # noqa: F401

TODAY = date(2026, 12, 22)


@pytest.fixture(autouse=True)
def ticks(monkeypatch):
    monkeypatch.setenv("LISTS_BY_PAGE", "false")
    get_settings.cache_clear()


@pytest.fixture
def xmas(monkeypatch):
    """Tuesday 22 December 2026, for the lists and for the calendar behind them."""
    class Day(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 22)

    monkeypatch.setattr(X, "_today", lambda: TODAY)
    monkeypatch.setattr(R, "_today_london", lambda: TODAY)
    monkeypatch.setattr(R, "date", Day)


def _d(m, d):
    return date(2027 if m == 1 else 2026, m, d)


GOOD = {"recycling": [_d(12, 23), _d(1, 7), _d(1, 20), date(2027, 2, 3)],
        "general": [_d(12, 31), _d(1, 13), _d(1, 27)]}


def _calendar(monkeypatch, dates=GOOD):
    """What the resident's own bins look like when the welcome goes out."""
    days = {}
    for cat, ds in dates.items():
        for d in ds:
            days.setdefault(d, []).append({"label": {"recycling": "Blue bin", "general": "Black bin",
                                                     "garden": "Garden waste"}[cat], "category": cat,
                                           "colour": {"recycling": "blue", "general": "black", "garden": None}[cat]})
    monkeypatch.setattr(X, "own_days", lambda db, user: dict(sorted(days.items())))


def _trust(monkeypatch, on=True):
    from app.services.demo import demo_postcode

    gss = demo_postcode("E8 3PB").gss_code
    monkeypatch.setattr(X, "SHOWS_CHRISTMAS", {gss} if on else set())


def _sent(db, *kinds):
    db.expire_all()
    return [o.body for o in db.scalars(select(Outbox).where(Outbox.kind.in_(kinds)).order_by(Outbox.created_at))]


def _row(db):
    db.expire_all()
    return db.scalar(select(ChangeLog).where(ChangeLog.kind == X.GOT))


def _later(db, minutes=6):
    """The worker's next look, this long after they signed up."""
    db.expire_all()
    return X.send_due(db, datetime.now(timezone.utc) + timedelta(minutes=minutes))


def _aged(db, minutes=6):
    """They signed up a while ago, so a tick sends straight away."""
    for r in db.scalars(select(ChangeLog).where(ChangeLog.kind == X.GOT)):
        r.detected_at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    db.commit()


# ---- the welcome -------------------------------------------------------------------------------

def test_the_roads_bins_come_5_minutes_after_sign_up_then_the_family_line(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch), _calendar(monkeypatch)
    uid = _on(client)
    code = db.get(User, uid).referral_code
    assert _later(db, 4) == 0 and _sent(db, "xmas_list", "xmas_family") == []
    assert _later(db) == 1 and _later(db) == 0  # once
    kinds = [o.kind for o in db.scalars(select(Outbox).order_by(Outbox.created_at))]
    assert kinds[0] == "welcome" and kinds[-3:] == ["xmas_list", "xmas_list", "xmas_family"]
    intro, bins = _sent(db, "xmas_list")
    assert intro == ("I've written down the whole road's Christmas bins. Pop them in the street "
                     "chat, someone always asks.")
    assert bins.splitlines() == [
        "*Elm Road bins over Christmas*", "Wed 23 Dec: \U0001F535 Blue bin", "Thu 31 Dec: \u26AB Black bin",
        "Thu 7 Jan: \U0001F535 Blue bin", "", f"\U0001F3A9 Courtesy of Binny: http://localhost:8000/r/{code}"]
    assert "12" not in bins.splitlines()[0]  # the road, never the house
    assert _sent(db, "xmas_family") == ["Off to family for Christmas? Send me their postcode and I'll do their bins too."]
    assert _row(db).diff == {"list": "sent"} and slack.posts == []
    assert db.get(User, uid).share_nudged_at is not None  # no Sunday share message on top


def test_after_christmas_day_it_says_holidays(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch), _calendar(monkeypatch)
    monkeypatch.setattr(X, "_today", lambda: date(2026, 12, 28))
    _on(client), _later(db)
    intro, bins = _sent(db, "xmas_list")
    assert "holiday bins" in intro and bins.startswith("*Elm Road bins over the holidays*\nThu 31 Dec")
    assert _sent(db, "xmas_family")[0].startswith("Got family somewhere else?")


@pytest.mark.parametrize("day", [date(2026, 12, 21), date(2027, 1, 1), date(2027, 12, 24)])
def test_nothing_extra_outside_the_window(client, db, slack, monkeypatch, day):
    monkeypatch.setattr(X, "_today", lambda: day)
    _on(client)
    assert _sent(db, "xmas_list", "xmas_family") == [] and _row(db) is None


@pytest.mark.parametrize("dates, why", [
    ({"recycling": [_d(12, 25), _d(1, 8), _d(1, 22)]}, "a collection on Fri 25 Dec"),
    ({"recycling": [_d(1, 1), _d(1, 15), _d(1, 29)]}, "a collection on Fri 1 Jan"),
    ({"recycling": [TODAY], "general": [_d(12, 29)]}, "Blue bin: nothing after today is published yet"),
])
def test_a_list_that_isnt_confirmed_is_never_put_up_for_a_tick(client, db, slack, xmas, monkeypatch, dates, why):
    _trust(monkeypatch), _calendar(monkeypatch, dates)
    uid = _on(client)
    u = db.get(User, uid)
    assert why in " ".join(X.problems(db, X.own_days(db, u), u.property.council, None, TODAY, u))
    _later(db)
    assert slack.posts == [] and _sent(db, "xmas_list") == [] and len(_sent(db, "xmas_family")) == 1
    assert _row(db).diff == {"list": "none"} and db.get(User, uid).share_nudged_at is None


@pytest.mark.parametrize("dates, last, said, title", [
    ({"recycling": [_d(12, 23)], "general": [_d(12, 30)]}, "Wed 30 Dec: \u26AB Black bin",
     "Christmas bins so far", "*Elm Road bins over Christmas, so far*"),
    ({"recycling": [_d(12, 23), _d(12, 30)]}, "Wed 30 Dec: \U0001F535 Blue bin",
     "Christmas bins so far", "*Elm Road bins over Christmas, so far*"),
    ({"recycling": [_d(12, 24)], "general": [_d(12, 24)]}, "Thu 24 Dec: \U0001F535 Blue bin and \u26AB Black bin",
     "Christmas Eve bins", "*Elm Road bins on Christmas Eve*"),
])
def test_a_council_that_only_publishes_the_next_date_gets_a_card_that_says_so(
        client, db, slack, xmas, monkeypatch, dates, last, said, title):
    _trust(monkeypatch), _calendar(monkeypatch, dates)
    uid = _on(client)
    draft = slack.posts[1]
    assert draft["text"].startswith("*Ready to send") and "what's out so far" in draft["text"]
    db.get(User, uid).last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    _aged(db)
    react(draft["ts"])
    intro, bins = _sent(db, "xmas_list")
    assert intro == f"I've written down the whole road's {said}. Pop them in the street chat, someone always asks."
    assert bins.splitlines()[0] == title and last in bins
    assert len(_sent(db, "xmas_family")) == 1


def test_the_so_far_words_after_christmas_and_without_a_road():
    days = {_d(12, 30): [{"label": "Black bin", "category": "general", "colour": "black"}]}
    after = date(2026, 12, 28)
    assert "the whole road's holiday bins so far." in X.street_intro("Elm Road", after, late=True, so_far=days)
    assert "the neighbours' Christmas bins so far." in X.street_intro(None, TODAY, late=True, so_far=days)
    # a whole list with only Christmas Eve in it is still the whole list
    assert "the whole road's Christmas bins." in X.street_intro("Elm Road", TODAY, late=True)


@pytest.mark.parametrize("title", [
    "Elm Road bins over Christmas, so far", "Elm Road bins on Christmas Eve", "Elm Road bins over the holidays, so far",
    "Next bins on Elm Road", "Elm Road bins over Christmas"])
def test_a_pasted_list_is_known_by_any_of_its_titles(client, db, slack, xmas, monkeypatch, title):
    _trust(monkeypatch, False), _calendar(monkeypatch)
    uid = _on(client)
    db.get(User, uid).last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    react(slack.human_reply(slack.posts[1]["thread_ts"], f"*{title}*\nThu 24 Dec: Blue bin"))
    assert len(_sent(db, "xmas_family")) == 1 and _row(db).diff["list"] == "sent"


def test_one_date_from_a_council_we_dont_know_still_isnt_put_up(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch, False), _calendar(monkeypatch, {"recycling": [_d(12, 23)]})
    _on(client), _later(db)
    assert slack.posts == [] and _sent(db, "xmas_list") == []


def test_another_homes_moved_day_vouches_for_the_council(client, db, slack, xmas, monkeypatch):
    """Ealing, 22 Dec 2026: one date per bin, so a new home can't show a move by itself."""
    _trust(monkeypatch, False), _calendar(monkeypatch, {"recycling": [_d(12, 30)]})
    uid = _on(client)
    council = db.get(User, uid).property.council
    assert slack.posts == [] and not X.council_shows_moves(db, council.id)
    for d in ("2026-12-15", "2026-12-22", "2026-12-31"):  # usually a Tuesday
        db.add(Snapshot(round_key="pc:other", council_id=council.id, source="council", adapter_version="1",
                        content_hash=d, raw={"bins": [{"type": "Food", "collectionDate": d}]}))
    db.commit()
    assert X.council_shows_moves(db, council.id)
    why = X.problems(db, X.own_days(db, None), council, None, TODAY)
    assert X.confident(X.own_days(db, None), council, why, db) and not X.confident(X.own_days(db, None), council, why)


def test_a_calendar_is_held_against_the_councils_notice():
    def days(*ds):
        return {d: [{"label": "Bin"}] for d in ds}

    moved = X.NOTICES["E07000077"]
    assert X.fits_notice(days(_d(12, 29), _d(1, 5)), moved)
    assert not X.fits_notice(days(_d(12, 24), _d(12, 31)), moved)  # still the usual Thursday
    assert not X.fits_notice(days(_d(12, 24)), moved)  # can't tell
    assert X.fits_notice(days(_d(12, 24), _d(1, 2), _d(1, 8)), moved)  # Friday's round, brought forward


def test_a_new_council_with_no_moved_day_in_its_calendar_isnt_confirmed(client, db, slack, xmas, monkeypatch):
    weekly = {"recycling": [_d(12, 23), _d(12, 30), _d(1, 6), _d(1, 13)]}
    _trust(monkeypatch, False), _calendar(monkeypatch, weekly)
    uid = _on(client)
    _later(db)
    assert slack.posts == [] and _sent(db, "xmas_list") == []
    council = db.get(User, uid).property.council
    monkeypatch.setattr(X, "CHECKED", {council.gss_code})  # until someone has read its Christmas page
    assert X.confident(X.own_days(db, None), council, [f"{council.name}'s online calendar may not include its Christmas changes."])


def test_a_council_we_havent_seen_christmas_changes_from_waits_too_and_a_tick_sends_it_once(
        client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch, False), _calendar(monkeypatch)
    uid = _on(client)
    draft = slack.posts[1]
    assert draft["text"].startswith("*Ready to send") and "Christmas changes are in it" in draft["text"]
    u = db.get(User, uid)
    u.last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    _aged(db)
    react(draft["ts"]), react(draft["ts"])
    intro, bins = _sent(db, "xmas_list")
    assert intro.startswith("I've written down the whole road's Christmas bins.")
    assert bins.startswith("*Elm Road bins over Christmas*\nWed 23 Dec")
    assert "> " + bins.splitlines()[1] in draft["text"]  # what they ticked is what went
    assert slack.posts[-1]["text"].startswith("Sent on WhatsApp") and slack.posts[-1]["thread_ts"] == draft["thread_ts"]
    assert _row(db).diff["list"] == "sent" and db.scalar(select(InboxReply)).approved_by == "UADNAN"
    order = db.scalars(select(Outbox).order_by(Outbox.created_at)).all()
    assert [o.kind for o in order][-3:] == ["xmas_list", "xmas_list", "xmas_family"]  # list, then family, once


def test_a_tick_in_the_first_5_minutes_waits_for_them(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch, False), _calendar(monkeypatch)
    uid = _on(client)
    db.get(User, uid).last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    react(slack.posts[1]["ts"]), react(slack.posts[1]["ts"])
    assert _sent(db, "xmas_list") == [] and "5 minutes after they signed up" in slack.posts[-1]["text"]
    assert _later(db) == 1
    kinds = [o.kind for o in db.scalars(select(Outbox).order_by(Outbox.created_at))]
    assert kinds[-3:] == ["xmas_list", "xmas_list", "xmas_family"]


def test_stop_in_the_first_5_minutes_means_no_list(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch), _calendar(monkeypatch)
    _on(client)
    say(client, "STOP")
    _later(db)
    assert _sent(db, "xmas_list", "xmas_family") == []


def test_a_list_put_right_by_hand_brings_the_family_question_too(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch, False), _calendar(monkeypatch)
    uid = _on(client)
    draft = slack.posts[1]
    db.get(User, uid).last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    react(slack.human_reply(draft["thread_ts"], "Hello! Two minutes."))
    assert _sent(db, "xmas_list", "xmas_family") == []
    react(slack.human_reply(draft["thread_ts"], "_Elm Road bins over Christmas_\nTue 29 Dec: Blue bin"))  # pasted into Slack
    assert len(_sent(db, "team_reply")) == 2 and len(_sent(db, "xmas_family")) == 1
    assert _row(db).diff["list"] == "sent"


def test_a_busy_day_doesnt_bury_slack_in_street_lists(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch, False), _calendar(monkeypatch)
    for i in range(X.STREET_DRAFTS_A_DAY):
        db.add(ChangeLog(scope="user", scope_id=f"u{i}", kind=X.GOT, diff={"list": "waiting"}))
    db.commit()
    uid = _on(client)
    _later(db)
    assert slack.posts == [] and len(_sent(db, "xmas_family")) == 1
    db.expire_all()
    assert X.row_for(db, db.get(User, uid)).diff == {"list": "none"}


def test_a_tick_after_24_hours_says_it_cannot_send(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch, False), _calendar(monkeypatch)
    uid = _on(client)
    db.get(User, uid).last_inbound_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.commit()
    react(slack.posts[1]["ts"])
    assert _sent(db, "xmas_list") == [] and "more than 24 hours" in slack.posts[-1]["text"]


def test_days_they_typed_in_themselves_are_checked_first(client, db, slack, xmas, monkeypatch):
    from app.models import UserBinSetting

    _trust(monkeypatch), _calendar(monkeypatch)
    uid = _on(client)
    b = db.scalar(select(UserBinSetting).where(UserBinSetting.user_id == uid))
    b.override_rule = {"freq": "weekly", "days": ["WED"]}
    db.commit()
    u = db.get(User, uid)
    assert X.problems(db, X.own_days(db, u), u.property.council, None, TODAY, u) == [
        "They typed in or changed some of the days themselves."]


def test_a_failure_never_costs_them_the_welcome(client, db, slack, xmas, monkeypatch):
    monkeypatch.setattr(X, "own_days", lambda *a: 1 / 0)
    uid = _on(client)
    assert _sent(db, "welcome") and _sent(db, "xmas_list", "xmas_family") == []
    assert db.get(User, uid).status.value == "active"


def test_no_slack_no_family_line(client, db, xmas, monkeypatch):
    _trust(monkeypatch), _calendar(monkeypatch)
    _on(client), _later(db)
    assert len(_sent(db, "xmas_list")) == 2 and _sent(db, "xmas_family") == []


def test_they_are_not_in_the_christmas_share_test(client, db, slack, xmas, monkeypatch):
    from tests.test_share_nudge import _send_first

    _trust(monkeypatch), _calendar(monkeypatch)
    uid = _on(client)
    _send_first(db, uid)
    assert say(client, "DONE") == "Nice one \U0001F44D"
    assert _sent(db, "xmas_signoff") == ["Enjoy Christmas, I've got the bin days covered \U0001F384"]
    assert _sent(db, "xmas_share", "share") == []
    assert db.scalar(select(ChangeLog).where(ChangeLog.kind == R.XMAS_KIND)) is None


# ---- a family postcode -------------------------------------------------------------------------

def _round(db, postcode="E8 4QA"):
    """The family's round already has a calendar."""
    p = schedule.resolve_property(db, postcode, "99", "3", "3, MILL LANE, LONDON, " + postcode)
    snap = Snapshot(round_key=p.round_key, council_id=p.council_id, content_hash="x", raw={})
    db.add(snap)
    db.flush()
    bt = schedule.get_or_create_bin_type(db, p.council, "Green bin")
    for d in (_d(12, 24), _d(1, 2), _d(1, 14)):
        db.add(CollectionEvent(round_key=p.round_key, bin_type_id=bt.id, date=d, snapshot_id=snap.id))
    db.commit()
    return p


@pytest.fixture
def family(client, db, slack, xmas, monkeypatch):
    _trust(monkeypatch), _calendar(monkeypatch)
    uid = _on(client)
    _later(db)
    monkeypatch.setattr(geo, "lookup_addresses", lambda pc, paid_ok=True, asker="": [
        geo.AddressHit("99", f"3, MILL LANE, LONDON, {pc}", "3"), geo.AddressHit("98", f"5, MILL LANE, LONDON, {pc}", "5")])
    db.get(User, uid).last_inbound_at = datetime.now(timezone.utc)
    db.commit()
    return uid


@pytest.mark.parametrize("text", ["E8 4QA", "e84qa", "Mum is at E8 4QA please!", "When are the bins at E8 4QA?"])
def test_a_postcode_gets_their_list_straight_back_when_every_date_checks_out(client, db, slack, family, text):
    _round(db)
    assert say(client, text) == "On it. Give me a little while."
    intro, bins = _sent(db, "xmas_list")[-2:]
    assert intro == "Here you go. One for whoever's on bin duty."
    assert bins.startswith("*Mill Lane bins over Christmas*\nThu 24 Dec: \U0001F7E2 Green bin")
    code = db.get(User, family).referral_code
    assert bins.endswith(f"\U0001F3A9 Courtesy of Binny: http://localhost:8000/r/{code}")
    card, copy = slack.posts  # nothing to tick, but the team can see it
    assert card["text"].startswith("*Wants the bins for family*") and text in card["text"]
    assert copy["text"].startswith("Sent the bins for Mill Lane, E8 ") and copy["thread_ts"] == card["ts"]


def test_a_family_list_that_might_be_wrong_waits_for_a_tick(client, db, slack, family, monkeypatch):
    _round(db)
    _trust(monkeypatch, False)
    assert say(client, "E8 4QA") == X.ON_IT
    before = len(_sent(db, "xmas_list"))
    draft = slack.posts[1]
    assert draft["text"].startswith("*Ready to send: bins for Mill Lane, E8 ")
    assert "> *Mill Lane bins over Christmas*" in draft["text"]
    react(draft["ts"])
    assert len(_sent(db, "xmas_list")) == before + 2


def test_an_unconfirmed_family_list_cant_be_ticked(client, db, slack, family, monkeypatch):
    _round(db)
    _trust(monkeypatch, False)
    monkeypatch.setattr(X, "shows_a_move", lambda days: False)
    say(client, "E8 4QA")
    before, draft = len(_sent(db, "xmas_list")), slack.posts[1]
    assert draft["text"].startswith("*Not confirmed: bins for Mill Lane")
    react(draft["ts"])
    assert len(_sent(db, "xmas_list")) == before and "aren't confirmed" in slack.posts[-1]["text"]


def test_a_list_with_christmas_day_on_it_cant_be_sent_even_with_a_tick(client, db, slack, family):
    """22 Dec 2026: a tick sent a Chelsea list with collections on 25 Dec and 1 Jan. There are none."""
    p = _round(db)
    e = db.scalars(select(CollectionEvent).where(CollectionEvent.round_key == p.round_key)).all()
    for ev, d in zip(e, (_d(12, 25), _d(1, 1), _d(1, 15))):
        ev.date = d
    db.commit()
    assert say(client, "E8 4QA") == X.ON_IT
    before, draft = len(_sent(db, "xmas_list")), slack.posts[1]
    assert draft["text"].startswith("*Needs correcting: bins for Mill Lane")
    react(draft["ts"])
    assert len(_sent(db, "xmas_list")) == before
    assert slack.posts[-1]["text"].startswith("Not sent: nobody collects on Fri 25 Dec and Fri 1 Jan.")
    react(slack.human_reply(draft["thread_ts"], "*Mill Lane bins over Christmas*\nSat 2 Jan: Green bin"))
    assert _sent(db, "team_reply") == ["*Mill Lane bins over Christmas*\nSat 2 Jan: Green bin"]


@pytest.mark.parametrize("error, why", [
    ("ConnectError: timed out", "Its site isn't answering us."),
    ("ValueError: Could not find results table wrapper", "That's ours to mend, not the council's"),
    ("adapter returned no collections", "nothing for the address we asked about")])
def test_a_council_that_doesnt_answer_goes_to_a_person_with_what_they_need(client, db, slack, family, monkeypatch, error, why):
    from app.adapters.base import AdapterError
    from app.services import jobs

    monkeypatch.setattr(schedule, "fetch_collections", lambda c, p: (_ for _ in ()).throw(AdapterError(error)))
    assert say(client, "E8 4QA") == X.ON_IT
    last = slack.posts[-1]["text"]
    assert last.startswith("*No list yet for E8") and why in last and "/r/" in last
    assert [j.scope_id for j in jobs.open_jobs(db, "lookup")]  # and it's a job, not only this person's bad luck
    assert _sent(db, "xmas_list")[2:] == []


def test_yes_asks_for_the_postcode_but_only_straight_after_the_offer(client, db, slack, family):
    assert say(client, "Yes please!") == "Lovely. What's their postcode?"
    assert say(client, "yes") != "Lovely. What's their postcode?"


def test_a_postcode_that_doesnt_exist(client, db, slack, family, monkeypatch):
    monkeypatch.setattr(geo, "lookup_postcode", lambda pc: (_ for _ in ()).throw(geo.BadPostcode(pc)))
    assert say(client, "ZZ9 9ZZ") == X.BAD_POSTCODE and slack.posts == []


@pytest.mark.parametrize("text", ["E8 3PB", "I've moved to E8 4QA", "my postcode is E8 4QA", "remind me at w10 4pm"])
def test_their_own_postcode_or_a_move_isnt_a_family_request(client, db, family, text):
    assert X.handle(db, db.get(User, family), PHONE, text) is None


def test_people_who_werent_offered_it_get_the_usual_handling(client, db, slack, monkeypatch):
    uid = _on(client)
    monkeypatch.setattr(X, "_today", lambda: TODAY)
    assert X.handle(db, db.get(User, uid), PHONE, "E8 4QA") is None


# ---- questions about Christmas -----------------------------------------------------------------

@pytest.fixture
def resident(client, db, slack, xmas, monkeypatch):
    """Someone signed up for a while, on two bins with a calendar we trust."""
    _trust(monkeypatch), _calendar(monkeypatch)
    uid = _on(client)
    monkeypatch.setattr(X, "upcoming", lambda db, u: {d: b for d, b in X.own_days(db, u).items() if d <= X.LAST_DAY})
    slack.posts.clear()
    return uid


@pytest.mark.parametrize("text", ["what are the days during christmas", "What\u2019s happening over Christmas",
                                  "When is my bin day over xmas?", "christmas?", "Is there a collection on boxing day?",
                                  "Are the bins collected on New Year's Day"])
def test_a_christmas_question_gets_their_actual_days(client, db, slack, resident, text):
    assert say(client, text) == (
        "Here are your Christmas bin days \U0001F384\n\nWed 23 Dec: \U0001F535 Blue bin\nThu 31 Dec: \u26AB Black bin\n"
        "Thu 7 Jan: \U0001F535 Blue bin\n\nI'll nudge you at 7pm the evening before each one.")
    assert slack.posts == []


def test_moved_days_say_what_they_replace_and_the_same_bins_are_said_once(client, db, slack, resident, monkeypatch):
    both = [{"label": "Recycling", "category": "recycling", "colour": "green"},
            {"label": "Waste", "category": "general", "colour": "black"}]
    days = [_d(12, 27), _d(12, 29), _d(1, 2), _d(1, 5), _d(1, 12), _d(1, 15)]
    monkeypatch.setattr(X, "own_days", lambda db, u: {d: both for d in days})
    rk = db.get(User, resident).property.round_key
    bt = db.scalars(select(CollectionEvent)).first().bin_type_id
    for a, b in ((_d(12, 25), _d(12, 27)), (_d(1, 1), _d(1, 2))):
        db.add(CollectionEvent(round_key=rk, bin_type_id=bt, date=b, moved_from=a))
    db.commit()
    assert say(client, "what are the days during christmas") == (
        "Here are your Christmas bin days \U0001F384\n\nSun 27 Dec (instead of Christmas Day)\nTue 29 Dec\n"
        "Sat 2 Jan (instead of New Year's Day)\nTue 5 Jan\n\n\U0001F7E2 Recycling and \u26AB General waste each time. "
        "I'll nudge you at 7pm the evening before each one.")


@pytest.mark.parametrize("dates", [{"recycling": [_d(12, 25), _d(1, 8)]}, {"recycling": [_d(1, 1), _d(1, 15)]}, {}])
def test_a_date_that_looks_wrong_is_never_given_out(client, db, slack, resident, monkeypatch, dates):
    _calendar(monkeypatch, dates)
    said = say(client, "when are the bins at christmas?")
    assert said == "Let me double-check your Christmas days with Hackney. I'll message you here."
    assert slack.posts[-1]["text"].startswith("*:rotating_light: Asked for their Christmas days, and ours look wrong*")


def test_a_council_that_publishes_one_date_at_a_time_says_so(client, db, slack, resident, monkeypatch):
    _calendar(monkeypatch, {"recycling": [_d(12, 23)], "general": [_d(12, 30)]})
    assert "Hackney only publishes a date or two at a time, so I'll nudge you at 7pm" in say(client, "christmas bins?")


def test_the_team_sees_answers_from_councils_we_havent_confirmed(client, db, slack, resident, monkeypatch):
    _trust(monkeypatch, False)
    assert say(client, "christmas bins?").startswith("Here are your Christmas bin days")
    assert "Binjamin gave the ones we hold" in slack.posts[-1]["text"]


@pytest.mark.parametrize("text", ["Merry Christmas!", "Happy Christmas to you too", "Thanks Binjamin, have a lovely Christmas",
                                  "You too!", "Merry Christmas and a happy new year", "thanks, you too",
                                  "Bins are out, thank you! Do have a great Christmas"])
def test_a_wish_gets_one_back(client, db, slack, resident, text):
    assert say(client, text) == "Merry Christmas! \U0001F384" and slack.posts == []


def test_new_year_wishes(client, db, slack, resident, monkeypatch):
    assert say(client, "Happy new year!") == "Happy new year! \U0001F389"
    monkeypatch.setattr(X, "_today", lambda: date(2027, 1, 2))
    assert say(client, "you too") == "Happy new year! \U0001F389"


@pytest.mark.parametrize("text, start", [
    ("Can I recycle Christmas wrapping paper?", "I don't know Hackney's rules"),
    ("My bin was missed because of Christmas", "Sorry about that. I can't report missed"),
    ("Bins weren't collected again. Happy Christmas.", "Sorry about that. I can't report missed"),
    ("Where do I put my Christmas tree", "")])
def test_other_christmas_messages_get_the_right_reply_or_a_person(client, db, slack, resident, text, start):
    said = say(client, text)
    assert said.startswith(start) and "for a bank holiday" not in said and "bin days" not in said
    assert len(slack.posts) == 1


def test_the_rest_of_the_year_is_unchanged(client, db, slack, resident, monkeypatch):
    monkeypatch.setattr(X, "_today", lambda: date(2027, 3, 20))
    assert say(client, "what happens at christmas?").startswith("When Hackney moves collections for a bank holiday")


# ---- words -------------------------------------------------------------------------------------

@pytest.mark.parametrize("line, name", [
    ("12, ELM ROAD, LONDON, E8 3PB", "Elm Road"),
    ("12 Church Street, Malmesbury, SN16 0AA", "Church Street"),
    ("FLAT 3, 28 STANLEY ROAD, MANCHESTER, M16 9QF", "Stanley Road"),
    ("Flat 14B, Kings Court, 5 High Street, Camden, NW1 8AA", "High Street"),
    ("Flat 2, Kings Court, London, NW1 8AA", "Kings Court"),
    ("ROSE COTTAGE, ST JOHN'S LANE, BATH, BA1 1AA", "St John's Lane"),
    ("7, THE SHAMBLES, YORK, YO1 7LZ", "The Shambles"),
    ("12A, ELM GROVE, HOVE", "Elm Grove"), ("4-6 Mill Lane, Bath", "Mill Lane"),
    ("MANOR FARM, CHIPPENHAM, SN14 6AA", None), ("Park Farm, Bath", None), ("", None), (None, None)])
def test_the_road_never_the_house(line, name):
    assert X.road(line) == name


def test_without_a_road_name_it_still_reads(db):
    assert X.street_intro(None, TODAY) == ("While I was there I wrote down the neighbours' Christmas bins. Pop "
                                           "them in the street chat, someone always asks.")


def test_the_list_goes_without_a_link_card(monkeypatch):
    from app.providers.messaging import MetaProvider

    seen = []
    monkeypatch.setattr(MetaProvider, "_post", lambda self, payload: seen.append(payload["text"]))
    MetaProvider().send("+44", "https://binjamin.uk/r/x", preview=False)
    MetaProvider().send("+44", "https://binjamin.uk/r/x")
    assert "preview_url" not in seen[0] and seen[1]["preview_url"] is True


def test_the_nightly_report_counts_them(client, db, slack, family, monkeypatch):
    _round(db)
    say(client, "E8 4QA")
    _trust(monkeypatch, False)
    say(client, "E8 4QA")
    end = datetime.now(timezone.utc) + timedelta(minutes=1)
    db.expire_all()
    lines = X.report_lines(db, end)
    assert "got their road's list: *1*" in lines[1] and "waiting: *1*" in lines[1]
    assert lines[2] == "\u2022 Family lists: 2 looked up, 1 sent"


def test_team_preview(client, db, slack, xmas, monkeypatch):
    from app.core.config import get_settings

    _calendar(monkeypatch)
    _on(client)
    before = len(_sent(db, "xmas_list"))
    monkeypatch.setattr(get_settings(), "xmas_preview_phones", PHONE)
    assert say(client, "xmas preview list").startswith("New sign-ups get this")
    assert len(_sent(db, "xmas_list")) == before + 2


def test_deleting_the_account_forgets_the_drafts(client, db, slack, family):
    _round(db)
    say(client, "E8 4QA")
    say(client, "DELETE YES")
    db.expire_all()
    assert db.scalars(select(ChangeLog).where(ChangeLog.kind.in_((X.GOT, X.DRAFT)))).all() == []




def test_a_council_we_know_is_failing_is_said_so_when_they_ask(client, db, slack, family):
    from app.services import jobs

    jobs.raise_job(db, "lookup:E09000012", "Hackney: lookups are failing")
    said = say(client, "E8 4QA")
    assert said == X.SLOWER.format(council="Hackney") and "Hackney's bin calendar" in said
