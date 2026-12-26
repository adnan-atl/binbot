"""With a business number set, sign-up ends with the resident saying hi from their own WhatsApp:
nothing is sent to a typed number until then, and the number that says hi is the one we keep."""
from urllib.parse import quote

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import Outbox, Reminder, ReminderStatus, User, UserStatus
from tests.test_flow import signup


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("META_DISPLAY_NUMBER", "+44 7700 900999")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("META_DISPLAY_NUMBER")
    get_settings.cache_clear()


def _turn_on(client, phone="07700900123"):
    uid = signup(client)["user_id"]
    assert client.post(f"/api/users/{uid}/phone", json={"phone": phone}).status_code == 200
    r = client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    assert r.status_code == 200
    return uid, r.json()


def _say(client, phone, text):
    return client.post("/api/inbound", json={"phone": phone, "text": text}).json()["reply"]


def _scheduled(db, uid):
    db.expire_all()
    return db.scalars(select(Reminder).where(Reminder.user_id == uid,
                                             Reminder.status == ReminderStatus.scheduled)).all()


def test_turning_on_waits_for_hi_and_sends_nothing(client, db, live):
    uid, res = _turn_on(client)
    code = res["start_code"]
    assert res["status"] == "awaiting_hi" and res["scheduled"] == 0
    assert len(code) == 6 and code.isalnum() and code == code.upper()
    # No code in the message: we know them by the number they message from
    assert res["start_link"] == "https://wa.me/447700900999?text=" + quote("Hi Binny, please start my bin reminders")
    assert code not in res["start_link"]
    user = db.get(User, uid)
    assert user.status == UserStatus.pending and user.start_code == code
    assert _scheduled(db, uid) == []
    assert db.scalar(select(Outbox)) is None  # nothing sent to the typed number
    # Asking again keeps the same code
    again = client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"}).json()
    assert again["start_code"] == code


def test_hi_from_the_typed_number_starts_reminders_and_sends_the_welcome(client, db, live, midday):
    uid, res = _turn_on(client)
    reply = _say(client, "+447700900123", f"Hi Binny, start my reminders {res['start_code']}")
    assert reply.startswith("Binny here!")
    assert "I've had a word with my friends at Hackney Council and got your bin rounds all worked out." in reply
    assert "I'll give you a nudge at 7pm the evening before." in reply
    db.expire_all()
    user = db.get(User, uid)
    assert user.status == UserStatus.active and user.start_code is None
    assert _scheduled(db, uid)
    welcome = db.scalar(select(Outbox).where(Outbox.kind == "welcome"))
    assert welcome.to_phone == "+447700900123" and reply.startswith(welcome.body)
    # Sent as separate messages: set up, then first collection, then saving him (no "bin me off" line)
    more = [o.body for o in db.scalars(select(Outbox).where(Outbox.kind == "welcome_more"))]
    assert len(more) == 2 and more[0].startswith("Next up") and more[1].startswith("Save my number")
    assert reply == "\n\n".join([welcome.body, *more])
    assert "STOP" not in reply
    # A second tap just says it's already on
    assert _say(client, "+447700900123", f"Hi Binny, start my reminders {res['start_code']}") == \
        'Your reminders are already on. Message "settings" to change them.'


def test_code_is_case_insensitive_and_wording_tolerant(client, db, live):
    uid, res = _turn_on(client)
    _say(client, "+447700900123", f"hello! START MY REMINDERS {res['start_code'].lower()} thanks")
    db.expire_all()
    assert db.get(User, uid).status == UserStatus.active


def test_hi_from_a_different_number_moves_the_user_to_that_number(client, db, live):
    uid, res = _turn_on(client, phone="07700900123")
    _say(client, "+447700900456", f"Hi Binny, start my reminders {res['start_code']}")
    db.expire_all()
    user = db.get(User, uid)
    assert user.phone_e164 == "+447700900456" and user.status == UserStatus.active
    assert db.scalar(select(Outbox).where(Outbox.kind == "welcome")).to_phone == "+447700900456"


def test_hi_from_a_number_another_account_holds_takes_it_over(client, db, live):
    old_uid, old = _turn_on(client, phone="07700900456")
    _say(client, "+447700900456", f"Hi Binny, start my reminders {old['start_code']}")
    new_uid, new = _turn_on(client, phone="07700900123")
    _say(client, "+447700900456", f"Hi Binny, start my reminders {new['start_code']}")
    db.expire_all()
    old_user, new_user = db.get(User, old_uid), db.get(User, new_uid)
    assert new_user.phone_e164 == "+447700900456" and new_user.status == UserStatus.active
    assert old_user.phone_e164 is None and old_user.status == UserStatus.stopped
    assert _scheduled(db, old_uid) == []


def test_a_typed_number_no_one_proved_can_be_typed_again(client, db, live):
    first_uid, _ = _turn_on(client, phone="07700900123")
    second_uid, _ = _turn_on(client, phone="07700900123")  # no 409: the first never said hi
    db.expire_all()
    assert db.get(User, first_uid).phone_e164 is None
    assert db.get(User, second_uid).phone_e164 == "+447700900123"


def test_unknown_code_from_unknown_number_gets_the_sign_up_reply(client, live):
    # A code we don't know: they start signing up in WhatsApp instead
    assert _say(client, "+447700900777", "Hi Binny, start my reminders ZZZZZZ").endswith(
        "What's your postcode?")


def test_without_a_business_number_reminders_start_straight_away(client, db):
    uid, res = _turn_on(client)
    assert res["status"] == "active" and res["scheduled"] > 0 and "start_link" not in res
    assert db.scalar(select(Outbox).where(Outbox.kind == "welcome"))


def test_page_has_the_say_hi_step(client):
    page = client.get("/").text
    assert 'data-screen="hi"' in page and "Last step:<br>say hi to Binny" in page
    assert 'id="hi-go"' in page and "Say hi on WhatsApp" in page


def test_welcome_has_no_invite_link(client, db, live):
    uid, res = _turn_on(client)
    reply = _say(client, "+447700900123", f"Hi Binny, start my reminders {res['start_code']}")
    assert "bin me off" not in reply
    assert "/?ref=" not in reply and "rookie" not in reply


def test_computer_sign_up_gets_a_qr_and_a_status_to_wait_on(client, db, live):
    uid, _ = _turn_on(client)
    assert client.get(f"/api/users/{uid}/status").json()["status"] == "pending"
    r = client.get(f"/api/users/{uid}/start-qr.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert b"<svg" in r.content
    code = db.scalar(select(User).where(User.id == uid)).start_code
    _say(client, "+447700900123", f"Hi Binny, start my reminders {code}")
    assert client.get(f"/api/users/{uid}/status").json()["status"] == "active"
    assert client.get(f"/api/users/{uid}/start-qr.svg").status_code == 404  # code used up


def test_im_bin_from_the_typed_number_starts_reminders(client, db, live):
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    reply = _say(client, "+447700900123", "Hey Binny, I'M BIN")
    assert reply.startswith("Binny here!")
    db.expire_all()
    assert db.get(User, uid).status == UserStatus.active
    assert _say(client, "+447700900123", "Hey Binny, I'M BIN").startswith("Your reminders are already on")


def test_the_plain_sign_up_message_starts_reminders(client, db, live):
    from app.services.reminders import hi_text
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    assert hi_text() == "Hi Binny, please start my bin reminders"
    assert _say(client, "+447700900123", hi_text()).startswith("Binny here!")
    db.expire_all()
    assert db.get(User, uid).status == UserStatus.active


def test_im_bin_from_another_number_claims_the_sign_up_by_postcode(client, db, live):
    uid = signup(client)["user_id"]  # postcode E8 3PB
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    ask = _say(client, "+447700900888", "hey binjamin i'm bin")
    assert ask.startswith("Hi! I couldn't find a sign-up for this number.")
    assert _say(client, "+447700900888", "e8 3pb").startswith("Binny here!")
    db.expire_all()
    u = db.get(User, uid)
    assert u.phone_e164 == "+447700900888" and u.status == UserStatus.active
    assert len(db.scalars(select(User)).all()) == 1  # the placeholder for the new number is gone


def test_claim_with_no_matching_sign_up_carries_on_as_a_whatsapp_sign_up(client, db, live):
    _say(client, "+447700900888", "Hey Binny, I'M BIN")
    assert _say(client, "+447700900888", "E8 1AA").startswith("Which one is your home?")


def test_welcome_doesnt_ask_them_to_share(client, db, live):
    """Too soon: they share after Binjamin has reminded them (first Done, or Sunday evening)."""
    from app.models import Outbox
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True,
                                                 "marketing_consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    reply = _say(client, "+447700900123", "Hey Binny, I'M BIN")
    assert "Binfluencer" not in reply and "Thought you might like" not in reply
    db.expire_all()
    assert not db.scalars(select(Outbox).where(Outbox.kind == "welcome_share")).all()
    assert db.get(User, uid).share_nudged_at is None  # still due their one share nudge


def test_fourth_welcome_message_asks_them_to_share_when_switched_on(client, db, live, monkeypatch):
    from app.core.config import get_settings
    from app.models import Outbox
    monkeypatch.setenv("SHARE_IN_WELCOME", "true")
    get_settings.cache_clear()
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True,
                                                 "marketing_consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    reply = _say(client, "+447700900123", "Hey Binny, I'M BIN")
    assert ("Help your community and become a certified Binfluencer. Copy & Paste my next "
            "message to your street's group chat or a friend.") in reply
    db.expire_all()
    # then the message to forward, on its own, with their tracked website link (no contact card)
    share = db.scalar(select(Outbox).where(Outbox.kind == "welcome_share"))
    code = db.get(User, uid).referral_code
    assert share.body.startswith("\U0001F3A9 Thought you might like this little gem!\n\nBinny is a "
                                 "free WhatsApp assistant that reminds you which bin to put out "
                                 "the night before collection. Keeps track of your council's "
                                 "schedule, so you don't have to.")
    assert share.body.endswith(f"/r/{code}")
    assert not db.scalars(select(Outbox).where(Outbox.kind == "welcome_card")).all()
    assert db.get(User, uid).share_nudged_at  # no second share nudge later


def test_contact_card_payload(monkeypatch):
    from app.core.config import get_settings
    from app.services.reminders import binjamin_card
    monkeypatch.setenv("META_DISPLAY_NUMBER", "+44 7700 900999")
    get_settings.cache_clear()
    assert binjamin_card() == {
        "name": {"formatted_name": "Binny", "first_name": "Binny"},
        "org": {"company": "Binny by Alfred"},
        "phones": [{"phone": "+44 7700 900999", "type": "WORK", "wa_id": "447700900999"}],
        "urls": [{"url": "http://localhost:8000", "type": "WORK"}]}
    get_settings.cache_clear()


def test_no_share_message_for_people_who_opted_out(client, db, live):
    uid = signup(client)["user_id"]
    client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True})
    client.post(f"/api/users/{uid}/reminders", json={"mode": "night_before", "time": "19:00"})
    assert "Binfluencer" not in _say(client, "+447700900123", "Hey Binny, I'M BIN")


def test_signing_up_after_tomorrows_reminder_time_gets_a_reminder_in_the_welcome(db):
    from datetime import date, datetime, timedelta
    from zoneinfo import ZoneInfo
    from app.models import ReminderMode
    from app.services import reminders

    u = User(referral_code="abcd1234", reminder_mode=ReminderMode.night_before, reminder_time="20:00",
             timezone="Europe/London")
    tomorrow = date(2026, 11, 10)
    bins = [{"label": "Recycling", "category": "recycling"}, {"label": "Waste", "category": "general"}]
    orig = reminders.effective_collections
    reminders.effective_collections = lambda db, user: {tomorrow: bins}
    try:
        late = datetime(2026, 11, 9, 23, 12, tzinfo=ZoneInfo("Europe/London"))
        assert reminders.tomorrow_note(db, u, now=late) == (
            "And don't forget your \u267B\uFE0F Recycling and \U0001F5D1\uFE0F General waste tomorrow!")
        early = datetime(2026, 11, 9, 19, 0, tzinfo=ZoneInfo("Europe/London"))
        assert reminders.tomorrow_note(db, u, now=early) is None  # the reminder will still come
    finally:
        reminders.effective_collections = orig


def test_signing_up_before_7am_on_a_collection_day_gets_today_in_the_welcome(db):
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    from app.models import ReminderMode
    from app.services import reminders

    u = User(referral_code="abcd1235", reminder_mode=ReminderMode.night_before, reminder_time="20:00",
             timezone="Europe/London")
    today = date(2026, 11, 6)
    bins = [{"label": "Recycling", "category": "recycling"}]
    orig = reminders.effective_collections
    reminders.effective_collections = lambda db, user: {today: bins}
    try:
        small_hours = datetime(2026, 11, 6, 0, 53, tzinfo=ZoneInfo("Europe/London"))
        assert reminders.tomorrow_note(db, u, now=small_hours) == (
            "And don't forget your \u267B\uFE0F Recycling today, out by 7am!")
        later = datetime(2026, 11, 6, 7, 30, tzinfo=ZoneInfo("Europe/London"))
        assert reminders.tomorrow_note(db, u, now=later) is None  # today's has gone by then
    finally:
        reminders.effective_collections = orig


def test_welcome_names_their_home_and_council_the_way_people_say_them():
    from types import SimpleNamespace as N
    from app.services.reminders import council_name, home_line

    def home(line, pc):
        return home_line(N(property=N(address_line=line, postcode=pc, locality=None)))
    assert home("46, SILVERDALE ROAD, PETTS WOOD, ORPINGTON, BR5 1NJ", "BR5 1NJ") == "46 Silverdale Road, Orpington"
    assert home("Flat 3, 12, ELM ROAD, LONDON, E8 3PB", "E8 3PB") == "Flat 3, 12 Elm Road, London"
    assert home("Manor Farm, Little Somerford, SN15 5JW", "SN15 5JW") == "Manor Farm, Little Somerford"
    assert council_name(N(property=N(council=N(name="Wiltshire")))) == "Wiltshire Council"
    assert council_name(N(property=N(council=N(name="Westminster City Council")))) == "Westminster City Council"


def test_saving_him_is_the_welcomes_last_message_with_no_contact_card(client, db, live, midday):
    uid, res = _turn_on(client)
    _say(client, "+447700900123", f"Hi Binny, start my reminders {res['start_code']}")
    db.expire_all()
    out = db.scalars(select(Outbox).order_by(Outbox.created_at)).all()
    assert [o.kind for o in out] == ["welcome", "welcome_more", "welcome_more"]
    assert out[1].body.startswith("Next up") and out[1].body.endswith("the evening before.")
    assert out[2].body == "Save my number as a contact so you don't lose me."


def test_a_failed_contact_card_never_costs_them_the_welcome(client, db, live, midday, monkeypatch):
    from app.services import reminders

    monkeypatch.setattr(reminders, "send_contact", lambda *a, **k: 1 / 0)
    uid, res = _turn_on(client)
    assert _say(client, "+447700900123", f"Hi Binny, start my reminders {res['start_code']}").startswith("Binny here!")
    db.expire_all()
    assert db.get(User, uid).status == UserStatus.active


def test_going_back_to_say_no_to_alfred_offers_is_kept(client, db):
    """The box says no, so leaving it empty is a yes. Going back to tick it has to undo that."""
    from app.models import User
    uid = signup(client)["user_id"]
    for ok in (True, False):
        client.post(f"/api/users/{uid}/phone", json={"phone": "07700900123", "consent": True,
                                                     "marketing_consent": ok})
        db.expire_all()
        u = db.get(User, uid)
        assert (u.marketing_consent_at is not None) is ok and u.consent_at
