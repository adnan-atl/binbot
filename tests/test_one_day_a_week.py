"""A holiday moves some of a bin's dates to another weekday. That isn't a second collection day."""
from datetime import date

import pytest

from app.services import checks
from app.services.normalize import describe_rule
from app.services.schedule import usual_for

BIRMINGHAM = "E08000025"


def _d(*days):
    return [date(2026 if m == 12 else 2027, m, d) for m, d in days]


def _shown(dates, gss=None):
    """Days and how often, the way schedule_for works them out for a new sign-up."""
    b = {"category": "recycling", "history": dates, **describe_rule(dates, lambda d: usual_for(gss, "recycling", d))}
    checks.run([b], "Anywhere", None, date(2026, 12, 23))
    return b["days"], b["frequency"]


@pytest.mark.parametrize("dates, days, often", [
    (_d((12, 31), (1, 13), (1, 27)), ["WED"], "fortnightly"),  # what the Birmingham resident was shown wrong
    (_d((12, 24), (12, 31), (1, 6), (1, 13)), ["WED"], "weekly"),
    (_d((12, 31), (1, 20), (2, 10)), ["WED"], "three_weekly"),
    (_d((12, 23), (1, 11), (1, 25)), ["MON"], "fortnightly"),  # the gap over Christmas doesn't decide it
    (_d((12, 3), (12, 17), (1, 14)), ["THU"], "fortnightly"),  # nor does a break in garden waste
    (_d((12, 28), (1, 1), (1, 4), (1, 8), (1, 11), (1, 15)), ["MON", "FRI"], "weekly"),  # really twice a week
    (_d((12, 28), (12, 31), (1, 4), (1, 7)), ["MON", "THU"], "weekly"),
])
def test_a_moved_date_isnt_a_second_day(dates, days, often):
    assert _shown(dates) == (days, often)


def test_the_councils_page_says_which_of_two_days_is_the_usual_one():
    # Seen after the round went out on its usual Wednesday: the page moves Wed 30 to Thu 31
    assert _shown(_d((12, 16), (12, 31)), BIRMINGHAM) == (["WED"], "fortnightly")
    assert _shown(_d((12, 16), (12, 31))) == (["THU"], "fortnightly")  # nothing to go by but the dates
