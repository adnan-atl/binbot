"""Glasgow's page writes dates as "Saturday 2nd January 2027" and doesn't show its Christmas
changes. Two residents on one street lost their January collections from the calendar (22 Dec 2026)."""
from datetime import date

from app.adapters.base import LookupInput
from app.adapters.overrides import glasgow
from app.services import reminders

PAGE = """<fieldset><ul>
<li><p>Your next Brown Bin day is Saturday 2nd January 2027. Brown Bins are emptied every 14 days.</p></li>
<li><p>Your next Green Bin day is Saturday 9th January 2027. Green Bins are emptied every 21 days.</p></li>
<li><p>Your next Blue Bin day is Saturday 26th December 2026. Blue Bins are emptied every 28 days.</p></li>
<li><p>Your next Purple Bin day is Tomorrow. Purple Bins are emptied every 56 days.</p></li>
<li><p>Your next Grey Bin day is Saturday 9th January 2027. Grey Bins are emptied every 28 days.</p></li>
</ul></fieldset><table class="Calendar"><tr><td title="Saturday, 26 December 2026">
<img title="blue bins are emptied every 28 days" src="../Images/Bins/blueBin.gif"></td></tr></table>"""


def _dates(html, today=date(2026, 12, 22)):
    out = {}
    for c in glasgow(LookupInput(postcode="G44 3AR", uprn="1"), html=html, today=today):
        out.setdefault(c.label, []).append(c.date)
    return out


def test_january_dates_are_read_and_christmas_is_skipped():
    got = _dates(PAGE)
    assert got["Grey Bin"][0] == got["Green Bin"][0] == date(2027, 1, 9)
    assert got["Brown Bin"][0] == date(2027, 1, 16)  # not 2 January
    assert got["Blue Bin"][0] == date(2027, 1, 23)   # not Boxing Day
    assert got["Purple Bin"] == [date(2026, 12, 23), date(2027, 2, 17)]


def test_green_and_purple_move_instead():
    html = PAGE.replace("Saturday 9th January 2027. Green", "Saturday 2nd January 2027. Green") \
               .replace("Tomorrow. Purple", "Friday 25th December 2026. Purple")
    got = _dates(html)
    assert got["Green Bin"][0] == date(2027, 1, 5) and got["Purple Bin"][0] == date(2026, 12, 28)


def test_watchdog_allows_a_longer_gap_only_around_christmas():
    two_weeks = reminders.WATCH_DRY
    for day, xmas in ((date(2026, 12, 22), True), (date(2027, 1, 2), True), (date(2026, 12, 10), False),
                      (date(2027, 1, 3), False), (date(2026, 7, 1), False)):
        assert reminders._over_christmas(day, day + two_weeks) is xmas, day
