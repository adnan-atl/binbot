"""The team inbox in Slack: what gets posted, and a ✅ on a reply sending it on WhatsApp once."""
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import InboxReply, InboxThread, Outbox, User
from app.services import inbox

PHONE = "+447700900123"


class FakeSlack:
    def __init__(self):
        self.posts, self.n, self.history = [], 0, {}

    def api(self, method, **body):
        if method == "auth.test":
            return {"ok": True, "user_id": "UBOT", "bot_id": "BBOT"}
        if method == "chat.postMessage":
            self.n += 1
            ts = f"100.{self.n:03d}"
            self.posts.append({**body, "ts": ts})
            self.history[ts] = {"ts": ts, "text": body["text"], "bot_id": "BBOT", "user": "UBOT",
                                **({"thread_ts": body["thread_ts"]} if body.get("thread_ts") else {})}
            return {"ok": True, "channel": "C123", "ts": ts}
        return {"ok": True}

    def get(self, method, **params):
        if method == "chat.getPermalink":
            return {"ok": True, "permalink": f"https://slack.test/{params['message_ts']}"}
        ts = params["ts"]
        return {"ok": True, "messages": [m for t, m in sorted(self.history.items()) if ts in (t, m.get("thread_ts"))]}

    def human_reply(self, thread_ts, text, user="UADNAN", bot_id=None):
        self.n += 1
        ts = f"100.{self.n:03d}"
        self.history[ts] = {"ts": ts, "thread_ts": thread_ts, "text": text, "user": user,
                            **({"bot_id": bot_id} if bot_id else {})}
        return ts


@pytest.fixture
def slack(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "shh")
    monkeypatch.setenv("SLACK_SIGNUPS_CHANNEL", "")  # on only in the sign-up tracker tests
    get_settings.cache_clear()
    fake = FakeSlack()
    monkeypatch.setattr(inbox, "_api", fake.api)
    monkeypatch.setattr(inbox, "_get", fake.get)
    inbox._me.clear()
    yield fake
    get_settings.cache_clear()


def _on(client):
    uid = client.post("/api/signup/start", json={
        "postcode": "e83pb", "uprn": "10000002", "house_number": "12",
        "address_line": "12, ELM ROAD, LONDON, E8 3PB"}).json()["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    return uid


def say(client, text, phone=PHONE):
    return client.post("/api/inbound", json={"phone": phone, "text": text}).json()["reply"]


def react(ts, user="UADNAN", reaction="white_check_mark"):
    inbox.handle_event({"type": "event_callback", "event": {
        "type": "reaction_added", "user": user, "reaction": reaction,
        "item": {"type": "message", "channel": "C123", "ts": ts}}})


def test_unrecognised_message_goes_to_the_inbox_with_context(client, db, slack):
    _on(client)
    say(client, "do you do bulky waste? got an old sofa")
    [card] = slack.posts
    assert card["channel"] == "binjamin-inbox"
    assert card["text"].startswith("*New message* · Elm Road, E8 · ")
    assert "reminders on" in card["text"] and "7pm the evening before" in card["text"]
    assert "…0123" in card["text"] and "+447700900123" not in card["text"]  # never the full number
    assert "Bins: " in card["text"] and "> do you do bulky waste? got an old sofa" in card["text"]
    assert "12" not in card["text"].split("·")[1]  # street only, no house number
    # A second message goes in the same thread
    say(client, "it's a big one")
    assert slack.posts[1]["thread_ts"] == card["ts"]
    assert len(db.scalars(select(InboxThread)).all()) == 1


def test_tick_on_a_reply_sends_it_once(client, db, slack):
    _on(client)
    say(client, "do you do bulky waste?")
    card = slack.posts[0]
    reply_ts = slack.human_reply(card["ts"], "Hi! Hackney collects bulky items: "
                                 "<https://hackney.gov.uk/bulky-waste|book here>. *£40* for 3 items")
    react(reply_ts)
    db.expire_all()
    [sent] = db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert sent.to_phone == PHONE
    assert sent.body == "Hi! Hackney collects bulky items: book here (https://hackney.gov.uk/bulky-waste). *£40* for 3 items"
    assert slack.posts[-1]["text"].startswith("Sent on WhatsApp") and "<@UADNAN>" in slack.posts[-1]["text"]
    react(reply_ts)  # a second ✅
    react(reply_ts, reaction="heavy_check_mark")
    assert len(db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()) == 1


def test_claude_draft_can_be_approved_but_our_own_posts_and_other_emojis_cannot(client, db, slack):
    _on(client)
    say(client, "when is christmas collection?")
    card = slack.posts[0]
    react(card["ts"])  # the card (their own words) is never sent back
    follow = slack.posts[-1]["ts"] if len(slack.posts) > 1 else None
    assert follow is None
    draft = slack.human_reply(card["ts"], "<@UCLAUDE> Collections move by a day over Christmas.",
                              user="UCLAUDE", bot_id="BCLAUDE")
    react(draft, reaction="eyes")  # not a tick: nothing
    db.expire_all()
    assert not db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    react(draft)
    db.expire_all()
    [sent] = db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert sent.body == "Collections move by a day over Christmas."


def test_a_reply_claude_posts_reaches_them_without_the_sent_using_line_or_emoji_names(client, db, slack):
    _on(client)
    say(client, "what time is it collected?")
    card = slack.posts[0]
    react(slack.human_reply(card["ts"], "Between 10am and 12 noon.\n\nNothing on Christmas Day :christmas_tree:"
                                        "\n*Sent using* <@U09K21UNBTJ|Claude>"))
    db.expire_all()
    [sent] = db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert sent.body == "Between 10am and 12 noon.\n\nNothing on Christmas Day \U0001F384"


@pytest.mark.parametrize("slack_text, whatsapp", [
    ("All set :+1: *Sent using* <@U09K21UNBTJ>", "All set \U0001F44D"),
    ("Done _Sent using_ @Claude", "Done"),
    ("Your bill was Sent using Royal Mail", "Your bill was Sent using Royal Mail"),  # only at the end
    ("you were great :blush:\nHave a lovely Christmas!", "you were great \U0001F60A\nHave a lovely Christmas!"),
    ("tonight:slightly_smiling_face:", "tonight\U0001F642"),
    ("Thanks :+1::skin-tone-3:", "Thanks \U0001F44D\U0001F3FC"),
    (":man-running::skin-tone-6: coming", "\U0001F3C3\U0001F3FF\u200D\u2642\uFE0F coming"),
    ("Two :wave::wave:", "Two \U0001F44B\U0001F44B"),
    ("Out by 7:30:00 or 10:100:2, bins: green: and blue", "Out by 7:30:00 or 10:100:2, bins: green: and blue"),
    ("our own :alfred_logo: stays", "our own :alfred_logo: stays"),
    ("see <https://example.org/a:100:b> :100:", "see https://example.org/a:100:b \U0001F4AF"),
])
def test_slack_text_becomes_whatsapp_text(slack_text, whatsapp):
    assert inbox.to_whatsapp(slack_text) == whatsapp


def test_after_24_hours_it_says_it_cannot_send(client, db, slack):
    uid = _on(client)
    say(client, "hello?")
    card = slack.posts[0]
    u = db.get(User, uid)
    u.last_inbound_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db.commit()
    react(slack.human_reply(card["ts"], "Hi, sorry for the wait"))
    db.expire_all()
    assert not db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert slack.posts[-1]["text"].startswith("Not sent: it's been more than 24 hours")
    assert not db.scalars(select(InboxReply)).all()


def test_their_answer_to_the_team_skips_the_menu(client, db, slack):
    _on(client)
    say(client, "can you help with my council tax?")
    react(slack.human_reply(slack.posts[0]["ts"], "We can't help with that one, sorry"))
    assert say(client, "ok thanks") == ""  # no not-understood menu
    assert slack.posts[-1]["text"] == "*New message*\n> ok thanks"


def test_talk_to_a_human_from_anyone(client, db, slack):
    assert say(client, "can I talk to a human please") == inbox.HANDED_OVER
    assert slack.posts[0]["text"].startswith("*:rotating_light: Wants a person* · not signed up")


def test_wrong_day_reports_are_posted(client, db, slack):
    from app.services.reminders import dispatch_due
    from app.models import Reminder

    uid = _on(client)
    first = db.scalar(select(Reminder).where(Reminder.user_id == uid).order_by(Reminder.send_at))
    dispatch_due(db, now_utc=first.send_at + timedelta(minutes=1))
    say(client, "WRONG")
    assert slack.posts[0]["text"].startswith("*Wrong collection day*")


def test_deleting_the_account_forgets_the_threads(client, db, slack):
    _on(client)
    say(client, "hello there")
    say(client, "DELETE YES")
    db.expire_all()
    assert not db.scalars(select(InboxThread)).all()


def test_off_without_a_token(client, db):
    _on(client)
    say(client, "do you do bulky waste?")
    assert not db.scalars(select(InboxThread)).all()


def _signed(body: bytes, secret="shh", ts=None):
    ts = str(int(ts or time.time()))
    sig = "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig, "Content-Type": "application/json"}


def test_slack_endpoint_checks_the_signature_and_answers_the_url_check(client, slack):
    body = json.dumps({"type": "url_verification", "challenge": "abc"}).encode()
    r = client.post("/webhooks/slack", content=body, headers=_signed(body))
    assert r.status_code == 200 and r.text == "abc"
    assert client.post("/webhooks/slack", content=body, headers=_signed(body, "wrong")).status_code == 403
    old = _signed(body, ts=time.time() - 600)
    assert client.post("/webhooks/slack", content=body, headers=old).status_code == 403


def test_every_sign_up_is_posted_to_the_signups_channel(client, db, slack, monkeypatch):
    monkeypatch.setenv("SLACK_SIGNUPS_CHANNEL", "binjamin-signups")
    get_settings.cache_clear()
    _on(client)  # website sign-up, no business number: reminders go on straight away
    [card] = [p for p in slack.posts if p["channel"] == "binjamin-signups"]
    head, detail = card["text"].split("\n")
    assert head == ":tada: New sign-up! That's 1 on Binny."
    assert detail.startswith("Hackney · checker took ") and detail.endswith("s")
    say(client, "hi", phone="+447700900555")
    for t in ("E8 1AA", "su:addr:1", "su:bins:ok", "su:time:18:00", "su:go:yes"):
        say(client, t, phone="+447700900555")
    assert [p["text"] for p in slack.posts if p["channel"] == "binjamin-signups"][-1].startswith(
        ":tada: New sign-up! That's 2 on Binny.\nHackney · ")


def test_a_council_site_that_doesnt_answer_fails_fast_and_is_one_job_however_many_it_happens_to(client, db, slack, monkeypatch):
    from app.adapters.base import AdapterError
    from app.services import jobs, schedule, signup
    asked_neighbours = []
    monkeypatch.setattr(schedule, "fetch_collections", lambda council, prop: (_ for _ in ()).throw(
        AdapterError("glasgow.gov.uk: The read operation timed out\nStacktrace:\n#0 0x60fda7cd81a2 <unknown>")))
    monkeypatch.setattr(signup, "rescue_round", lambda db, prop: asked_neighbours.append(1) or False)
    for _ in range(3):
        r = client.post("/api/signup/start", json={"postcode": "e83pb", "uprn": "10000002", "house_number": "12"})
        assert r.status_code == 200
    assert not asked_neighbours  # same site for the neighbours: don't wait through it twice more
    assert [p for p in slack.posts if p["channel"] == "binjamin-inbox"] == []  # nobody is pinged
    db.expire_all()
    [job] = jobs.open_jobs(db)
    assert job.diff["title"] == "Hackney: lookups are failing" and job.diff["times"] == 3
    assert job.diff["lines"] == ["Last one: its site didn't answer in time. People there are asked to type their bins in."]
    assert job.diff["who"] == ["E8"]  # postcode district only, no house number


def test_a_slow_lookup_that_works_is_nobodys_job(client, db, slack, monkeypatch):
    from app.services import jobs, signup
    monkeypatch.setattr(signup, "SLOW_LOOKUP_SECONDS", -1)  # every lookup counts as slow
    client.post("/api/signup/start", json={"postcode": "e83pb", "uprn": "10000002", "house_number": "12"})
    assert slack.posts == [] and jobs.open_jobs(db) == []


def test_unreachable_spots_sites_that_dont_answer():
    from app.adapters.base import unreachable
    assert unreachable("glasgow.gov.uk: The read operation timed out")
    assert unreachable("X: timed out after 90s") and unreachable("403 Forbidden")
    assert unreachable("SSLError: Max retries exceeded (Caused by SSLError(1, '[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] handshake failure'))")
    assert not unreachable("SSLError: certificate verify failed: unable to get local issuer certificate")  # another scraper may cope
    assert not unreachable("adapter returned no collections") and not unreachable(None)


def test_stale_sign_up_buttons_and_share_links_dont_reach_the_team(client, db, slack):
    _on(client)
    assert say(client, "su:go:nomkt").startswith("You're already signed up")
    assert say(client, "https://binjamin.uk/r/ifiy-la0").startswith("That's a share link")
    assert not [p for p in slack.posts if p["channel"] == "binjamin-inbox"]


def test_sign_up_card_says_how_the_checker_went():
    from types import SimpleNamespace as N
    from app.services.inbox import signup_card

    class Q:  # stands in for the session: only the total is asked for
        def scalar(self, *a): return 7
        def scalars(self, *a): return []
    def card(secs, source):
        u = N(property=N(council=N(name="Glasgow City")), lookup_seconds=secs, lookup_source=source)
        return signup_card(Q(), u, "website").split("\n")[1]
    assert card(12.4, "manual") == "Glasgow City · their council isn't answering, so their days come later"
    assert card(0.3, "neighbours") == "Glasgow City · instant (a neighbour's calendar)"
    assert card(34.6, "council") == "Glasgow City · checker took 35s"


def test_sign_up_card_for_somebody_who_was_stuck():
    # 23 Dec 2026: three people switched on with their council's own dates, a day after their first try
    # failed, came out as "checker failed after 0s, bins added by hand"
    from types import SimpleNamespace as N
    from app.services.inbox import signup_card

    class Q:
        def scalar(self, *a): return 7
        def scalars(self, *a): return []
    def card(joined, bin_type, source="manual"):
        u = N(property=N(council=N(name="Trafford")), lookup_seconds=0.0, lookup_source=source,
              created_at=joined, bin_settings=[N(bin_type_id=bin_type)])
        return signup_card(Q(), u, "WhatsApp").split("\n")[1]
    now = datetime.now(timezone.utc)
    late = card(now - timedelta(hours=20), "b1")
    assert late.startswith("Trafford · no days from the council at first, but it has them now · joined ")
    assert late.endswith("only switched on now") and "failed" not in late
    assert "joined" not in card(now, "b1")
    assert card(now, None) == "Trafford · checker failed after 0s, bins added by hand"
    assert "only switched on now" in card(now - timedelta(hours=20), "b1", "council")


def test_sign_up_card_for_a_council_we_never_ask():
    # Buckinghamshire, 23 Dec 2026: "checker failed after 0s", when there was no checker to fail
    from types import SimpleNamespace as N
    from app.services.inbox import signup_card

    class Q:
        def scalar(self, *a): return 7
        def scalars(self, *a): return []
    def card(bins):
        u = N(property=N(council=N(name="Buckinghamshire", gss_code="E06000060")), lookup_seconds=0.0,
              lookup_source="manual", bin_settings=bins)
        return signup_card(Q(), u, "website").split("\n")[1]
    assert card(["Recycling"]) == "Buckinghamshire · their council doesn't let us look, so they typed their bins in"
    assert card([]) == "Buckinghamshire · their council doesn't let us look, and they haven't typed any bins in"


def test_sign_up_card_flags_bins_changed_by_hand(client, db, slack, monkeypatch):
    from app.models import CollectionEvent, UserBinSetting, User
    from app.services.inbox import signup_card
    uid = client.post("/api/signup/start", json={"postcode": "e83pb", "uprn": "10000002",
                                                  "house_number": "12"}).json()["user_id"]
    db.add(UserBinSetting(user_id=uid, label="Garden", category="garden",
                          override_rule={"days": ["TUE"], "frequency": "weekly"}))
    db.commit()
    assert "1 bin added by hand" in signup_card(db, db.get(User, uid), "website")
    db.get(User, uid).lookup_source = "manual"  # the first try failed, and the council's bins came later
    card = signup_card(db, db.get(User, uid), "website")
    assert "it has them now · 1 bin added by hand" in card and "failed" not in card
    db.get(User, uid).lookup_source = "council"
    # Only "how often" on a council bin (same day as the council's) is routine, and says so;
    # a different day is a disagreement.
    theirs = db.scalars(select(UserBinSetting).where(UserBinSetting.user_id == uid,
                                                     UserBinSetting.bin_type_id.is_not(None))).all()
    ev = db.scalar(select(CollectionEvent).where(CollectionEvent.bin_type_id == theirs[0].bin_type_id))
    day = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"][ev.date.weekday()]
    other = "MON" if day != "MON" else "TUE"
    theirs[0].override_rule = {"days": [day], "frequency": "fortnightly"}
    db.commit()
    assert "how often set on 1 bin" in signup_card(db, db.get(User, uid), "website")
    theirs[0].override_rule = {"days": [other], "frequency": "weekly"}
    db.commit()
    card = signup_card(db, db.get(User, uid), "website")
    assert "day changed on 1 bin" in card and "how often" not in card


def _with_files(slack, ts, files):
    slack.history[ts]["files"] = files
    return ts


PNG = {"name": "storyboard.png", "mimetype": "image/png", "size": 2048,
       "url_private_download": "https://files.slack.com/x/storyboard.png"}


def test_a_picture_goes_with_the_text_as_its_caption(client, db, slack, monkeypatch):
    fetched = []
    monkeypatch.setattr(inbox, "_download", lambda url: fetched.append(url) or b"\x89PNG" * 512)
    _on(client)
    say(client, "what does it look like?")
    card = slack.posts[0]
    react(_with_files(slack, slack.human_reply(card["ts"], "Here's the storyboard"), [PNG]))
    db.expire_all()
    [sent] = db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert fetched == [PNG["url_private_download"]]
    assert sent.body == "[Image, 2 KB] Here's the storyboard" and not sent.error
    assert slack.posts[-1]["text"].startswith("Sent on WhatsApp")


def test_a_picture_on_its_own_goes_too(client, db, slack, monkeypatch):
    monkeypatch.setattr(inbox, "_download", lambda url: b"x" * 4096)
    _on(client)
    say(client, "do you take old paint tins?")
    card = slack.posts[0]
    react(_with_files(slack, slack.human_reply(card["ts"], ""), [PNG]))
    db.expire_all()
    [sent] = db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert sent.body == "[Image, 4 KB]"


def test_it_says_why_when_it_cant_send_a_file(client, db, slack, monkeypatch):
    monkeypatch.setattr(inbox, "_download", lambda url: None)  # no files:read scope
    _on(client)
    say(client, "do you take old paint tins?")
    card = slack.posts[0]
    react(_with_files(slack, slack.human_reply(card["ts"], ""), [PNG]))
    assert "files:read" in slack.posts[-1]["text"]
    react(_with_files(slack, slack.human_reply(card["ts"], ""),
                      [{"name": "a.pdf", "mimetype": "application/pdf", "size": 10}]))
    assert slack.posts[-1]["text"].startswith("Not sent: there's nothing WhatsApp can take")
    react(_with_files(slack, slack.human_reply(card["ts"], ""), [{**PNG, "size": 6 * 1024 * 1024}]))
    assert "over 5 MB" in slack.posts[-1]["text"]
    db.expire_all()
    assert not db.scalars(select(Outbox).where(Outbox.kind == "team_reply")).all()
    assert not db.scalars(select(InboxReply)).all()


def test_a_link_whose_name_slack_cut_short_goes_out_as_the_link():
    from app.services.inbox import to_whatsapp

    assert to_whatsapp("Courtesy of Binny: <https://binjamin.uk/r/abc12345|binjamin.uk/r/…>") == \
        "Courtesy of Binny: https://binjamin.uk/r/abc12345"
    assert to_whatsapp("<https://example.org/a|our page>") == "our page (https://example.org/a)"
