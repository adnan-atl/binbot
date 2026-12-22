"""The nightly growth report (services/daily_report.py): the day's numbers from the database,
plus PostHog's visits and funnel when it can be read, posted to #binjamin-analytics."""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import Council, CouncilStatus, Reminder
from app.services import daily_report as R
from app.services.reminders import dispatch_due
from tests.test_flow import signup

LONDON = R.LONDON
TODAY = datetime.now(LONDON).date()


def switch_on(client, phone, ref=None, offers=True):
    uid = signup(client, ref=ref)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": phone, "consent": True,
                                                  "marketing_consent": offers})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    return uid


@pytest.fixture
def day(client, db):
    """Two residents switched on today, one from the other's invite link; a reminder sent and
    replied to."""
    uid = switch_on(client, "07700900123")
    code = client.get(f"/api/users/{uid}/referral").json()["code"]
    client.get(f"/r/{code}", follow_redirects=False, headers={"user-agent": "Mozilla/5.0"})
    switch_on(client, "07700900456", ref=code, offers=False)
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    first.send_at = datetime.now(LONDON) - timedelta(minutes=5)
    db.commit()
    dispatch_due(db)
    client.post("/api/inbound", json={"phone": "+447700900123", "text": "done"})
    return uid


def test_window_is_a_london_day():
    start, end = R.window(datetime(2026, 7, 1).date())
    assert start.isoformat() == "2026-06-30T23:00:00+00:00" and end - start == timedelta(hours=24)
    start, end = R.window(datetime(2026, 10, 25).date())  # clocks go back: 25 hours
    assert end - start == timedelta(hours=25)


def test_database_numbers(day, db):
    d = R.db_day(db, *R.window(TODAY))
    assert d.started == 2 and d.started_invited == 1
    assert d.switched_on == 2 and d.switched_on_invited == 1
    assert d.invite_clicks == 1 and d.referrals == 1
    assert d.reminders_sent == 1 and d.reminders_replied == 1 and d.replies["done"] == 1
    assert d.councils["Hackney"]["lookups"] == 2
    assert d.consented == 2 and d.offers_out == 1 and d.on_offers_out == 1


def test_report_without_posthog(day, db):
    text = R.build(db, TODAY)
    assert "Sign-ups started: *2*" in text and "Switched on: *2*" in text
    assert "Invite link clicks: 1" in text and "invited switched on: 1" in text
    assert "From an invite today: 50%" in text
    assert "not enough data yet" in text  # K-factor needs 10 switch-ons
    assert "Not available: set POSTHOG_PERSONAL_API_KEY" in text
    assert "Replied to: 100% (Done 1)" in text
    assert "*🎩 Alfred offers*" in text and "Opted out: *1* of 2 who gave their number (*50%*)" in text
    assert "Of today's switch-ons: 1 can hear about Alfred, 1 opted out" in text
    assert "All active residents: *1* of 2 can hear about Alfred (*50%*)" in text
    assert "07700" not in text and "E8" not in text  # nobody's details


def test_report_with_posthog_and_problem_councils(day, db, monkeypatch):
    fake = {"events": {"reminders_paused": 2, "account_deleted": 1},
            "sessions": {"$pageview": 40, "screen_viewed:postcode": 20, "postcode_looked_up": 18,
                         "calendar_loaded": 15, "calendar_confirmed": 14, "phone_added": 10,
                         "turn_on_tapped": 8},
            "sources": [("direct", 25), ("invite link", 15)], "shares": {"WhatsApp": 3},
            "calendar_failed": {"Glasgow City": 2}, "via": {"website": 2},
            "hello": {"phone": [4, 3], "computer": [2, 0]},
            "sites": R._sites([("oat", 30), ("og", 10)], [("oat", 1), ("og", 1), ("", 1)]),
            "ab": R._ab([("pink", 20, 10), ("green", 20, 14)], [("pink", 1), ("green", 2), ("", 1)]),
            "offers": R._offers([("out", 6, 5), ("in", 4, 1)], [("out", 2), ("in", 1), ("", 3)])}
    monkeypatch.setattr(R, "posthog_day", lambda s, e: fake)
    glasgow = db.scalar(select(Council).where(Council.name == "Hackney"))
    glasgow.status = CouncilStatus.broken
    lambeth = Council(name="Lambeth", gss_code="E09000022", status=CouncilStatus.degraded)
    db.add(lambeth)  # failing, but nobody lives there yet: not worth a line
    db.commit()
    text = R.build(db, TODAY)
    assert "Visits: *40*" in text and "visit → switched on: *5%*" in text
    assert "Postcode screen: 20 (50%)" in text
    assert "Biggest drop: *Postcode screen*" in text
    assert "invite link 15" in text and "WhatsApp 3" in text
    assert "Paused 2" in text and "deleted 1" in text
    assert "*Glasgow City*: 2 bin days not found on the site" in text
    assert "Health check failing: " + glasgow.name in text and "Lambeth" not in text
    assert "*🧪 Button test*" in text
    assert "🩷 Pink: 20 visits → 10 to postcode (50%) → *1 switched on (5%)*" in text
    assert "💚 Green: 20 visits → 14 to postcode (70%) → *2 switched on (10%)*" in text
    assert "Too early to call" in text
    assert text.index("Pink:") < text.index("Green:")
    assert "*🧪 Offers test*" in text
    assert "Opt-out (tick to say no): 6 gave a number → *5 OK with offers (83%)* · 2 switched on" in text
    assert "Opt-in (tick to say yes): 4 gave a number → *1 OK with offers (25%)* · 1 switched on" in text
    assert "Tapped turn on reminders → switched on: computer 0/2 (0%), phone 3/4 (75%)" in text
    assert "• binjamin.uk: 30 visits → 1 switched on" in text
    assert "• /d/og: 10 visits → 1 switched on" in text and "• WhatsApp only: 1 switched on" in text


def design_report(db, monkeypatch, visits, on, day=None):
    """The report for a day after the change, with PostHog's two design queries faked."""
    monkeypatch.setenv("POSTHOG_PERSONAL_API_KEY", "phx_test")
    monkeypatch.setenv("POSTHOG_PROJECT_ID", "1")
    get_settings.cache_clear()
    monkeypatch.setattr(R, "posthog_day", lambda s, e: None)
    asked = []

    def hogql(query):
        asked.append(query)
        return on if "reminders_switched_on" in query else visits

    monkeypatch.setattr(R, "_hogql", hogql)
    return R.build(db, day or date(2026, 12, 23)), asked


def test_new_design_against_the_old_one(db, monkeypatch):
    text, asked = design_report(db, monkeypatch, [("old", 349, 82, 90), ("new", 40, 9, 10)],
                                [("old", 40, 28), ("new", 6, 4)])
    assert "New, since 22 Dec: 40 visits → 9 to postcode (22%) → *6 switched on (15%)*" in text
    assert "Old, 23 Nov to 20 Dec: 349 visits → 82 to postcode (23%) → *40 switched on (11%)*" in text
    assert "Without invite links: new 7% (2 of 30), old 5% (12 of 259)" in text
    assert "Too early to call: needs about 200 visits" in text
    for q in asked:  # four whole weeks, then from the 22nd to the end of the day: never the 21st
        assert "timestamp >= toDateTime('2026-11-23 00:00:00') AND timestamp < toDateTime('2026-12-21 00:00:00')" in q
        assert "timestamp >= toDateTime('2026-12-22 00:00:00') AND timestamp < toDateTime('2026-12-24 00:00:00')" in q


@pytest.mark.parametrize("switched_on, verdict", [
    (26, "No clear difference so far"), (50, "converting better"), (4, "converting worse")])
def test_new_design_is_only_called_on_a_real_gap(db, monkeypatch, switched_on, verdict):
    text, _ = design_report(db, monkeypatch, [("old", 349, 82, 0), ("new", 200, 50, 0)],
                            [("old", 40, 0), ("new", switched_on, 0)])
    assert verdict in text and "Too early" not in text


def test_new_design_with_no_visits_yet(db, monkeypatch):
    text, _ = design_report(db, monkeypatch, [("old", 349, 82, 90)], [("old", 40, 28)])
    assert "New, since 22 Dec: 0 visits → 0 to postcode (–) → *0 switched on (–)*" in text


def test_no_design_section_before_the_change_or_without_posthog(db, monkeypatch):
    text, asked = design_report(db, monkeypatch, [], [], day=date(2026, 12, 21))
    assert "New design" not in text and not asked
    monkeypatch.setenv("POSTHOG_PERSONAL_API_KEY", "")
    get_settings.cache_clear()
    assert "New design" not in R.build(db, date(2026, 12, 23))


def test_report_still_goes_out_when_the_design_query_fails(db, monkeypatch):
    def broken(query):
        raise RuntimeError("PostHog is down")

    design_report(db, monkeypatch, [], [])
    monkeypatch.setattr(R, "_hogql", broken)
    text = R.build(db, date(2026, 12, 23))
    assert "Couldn't be read from PostHog this time" in text and "Problem councils" in text


def test_k_factor(client, db):
    for i in range(10):
        switch_on(client, f"0770090{i:04d}")
    k, n = R.k_factor(db, datetime.now(LONDON) + timedelta(minutes=1))
    assert n == 10 and k == 0.0


def test_posts_to_the_analytics_channel(day, db, monkeypatch):
    from app.services import inbox

    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    get_settings.cache_clear()
    calls = []

    def api(method, **body):
        calls.append((method, body))
        if method == "chat.postMessage" and body["channel"] == "binjamin-analytics":
            return {"ok": False, "error": "not_in_channel"}
        return {"ok": True}

    monkeypatch.setattr(inbox, "_api", api)
    monkeypatch.setattr(inbox, "_get", lambda m, **p: {"channels": [{"id": "C1", "name": "binjamin-analytics"}]})
    assert R.post(db, TODAY)
    assert [m for m, _ in calls] == ["chat.postMessage", "conversations.join", "chat.postMessage"]
    assert calls[-1][1]["channel"] == "C1" and "daily report" in calls[-1][1]["text"]


def test_off_without_slack(db):
    assert R.post(db, TODAY) is False


def test_bursts_counts_separate_runs():
    from datetime import datetime, timedelta
    from app.services.daily_report import bursts

    t = datetime(2026, 12, 20, 18, 0)
    run1 = [t, t + timedelta(minutes=10), t + timedelta(minutes=40)]
    run2 = [t + timedelta(hours=3), t + timedelta(hours=3, minutes=5), t + timedelta(hours=3, minutes=50)]
    assert bursts(run1 + run2 + [t + timedelta(hours=8)]) == 2
    assert bursts(run1[:2]) == 0


def test_xmas_test_counts_sign_ups_near_each_arm(client, db, monkeypatch):
    from app.models import ChangeLog, User

    monkeypatch.setattr(R, "XMAS_TEST_FROM", TODAY - timedelta(days=1))
    prompted = switch_on(client, "07700900123")
    ChangeLog_ = ChangeLog(scope="user", scope_id=prompted, kind=R.XMAS_KIND,
                           diff={"arm": "prompt", "segment": "street", "sent": "2026-12-18T19:00:00"})
    db.add(ChangeLog_)
    db.commit()
    switch_on(client, "07700900456")  # same test postcode as the prompted resident
    start, end = R.window(TODAY)
    x = R.xmas_test(db, start, end)
    assert x["started"] and x["seg"]["street"] == 1
    assert x["by_arm"]["prompt"] == 1 and x["by_arm"]["control"] == 0
    assert any("Christmas share test" in line for line in R._xmas_lines(db, start, end))
