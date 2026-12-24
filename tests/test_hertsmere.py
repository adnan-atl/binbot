"""Hertsmere: the council's search names the round, its PDF calendars give the weeks (overrides.hertsmere).
On 24 Dec 2026 a home there was booked for all four bins every Monday, Mon 28 Dec among them."""
from datetime import date

import pytest

from app.adapters.base import AdapterError, NoCollectionsForAddress
from app.adapters.overrides import hertsmere_rows
from app.services import holidays, xmas_check

GSS, TODAY = "E07000098", date(2026, 12, 24)


def page(*rows):
    cells = "".join("<tr>" + "".join(f"<td><div>{c}</div></td>" for c in r) + "</tr>" for r in rows)
    return f'<h3>Collection days</h3><table class="table listing table-striped"><tbody>{cells}</tbody></table>'


def rounds(day, letter):  # the names the council's search gives
    d = day[:3]
    return page(("Recycling", day, f"Rec 1 {d} {letter}"), ("Green", day, f"Green 1 {d} {letter}"),
                ("Refuse", day, f"Refuse {d} 1 {letter}"), ("Food", day, f"Food 5 {d}"))


def out(html, label, today=TODAY):
    return [c.date for c in hertsmere_rows(html, today) if c.label == label]


def test_black_one_week_and_brown_the_next():
    b = rounds("Monday", "B")
    assert out(b, "Refuse")[:3] == [date(2026, 12, 29), date(2027, 1, 11), date(2027, 1, 25)]
    assert out(b, "Recycling")[:2] == out(b, "Green")[:2] == [date(2027, 1, 4), date(2027, 1, 18)]
    assert out(b, "Food")[:3] == [date(2026, 12, 29), date(2027, 1, 4), date(2027, 1, 11)]
    a = rounds("Monday", "A")
    assert out(a, "Recycling")[:2] == [date(2026, 12, 29), date(2027, 1, 11)]
    assert out(a, "Refuse")[:2] == [date(2027, 1, 4), date(2027, 1, 18)]
    assert out(a, "Green")[0] == date(2027, 1, 11)  # none over the two weeks


def test_the_first_of_two_days():
    assert out(rounds("Tuesday", "B"), "Refuse")[0] == date(2026, 12, 29)
    assert out(rounds("Thursday", "A"), "Refuse", date(2026, 12, 20))[0] == date(2026, 12, 23)
    assert out(rounds("Friday", "B"), "Refuse")[0] == date(2027, 1, 2)


def test_a_day_later_after_a_bank_holiday():
    assert out(rounds("Monday", "B"), "Food", date(2027, 3, 22))[:3] == [
        date(2027, 3, 22), date(2027, 3, 30), date(2027, 4, 5)]
    assert out(rounds("Friday", "B"), "Food", date(2027, 3, 22))[:2] == [date(2027, 3, 27), date(2027, 4, 3)]
    assert out(rounds("Thursday", "B"), "Food", date(2027, 3, 22))[0] == date(2027, 3, 25)


def test_never_a_guess():
    with pytest.raises(AdapterError):
        hertsmere_rows(page(("Refuse", "Monday", "Refuse Mon 1")), TODAY)  # no A or B
    with pytest.raises(AdapterError):
        hertsmere_rows(page(("Refuse", "Monday", "Refuse Mon 1 A"), ("Green", "Monday", "Green 1 Mon B")), TODAY)
    with pytest.raises(AdapterError):
        hertsmere_rows(rounds("Monday", "A"), date(2027, 7, 1))  # past the calendars we've read
    with pytest.raises(NoCollectionsForAddress):
        hertsmere_rows("<h3>Collection days</h3>", TODAY)


@pytest.mark.parametrize("letter", "AB")
@pytest.mark.parametrize("day", ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"])
def test_agrees_with_the_christmas_page(day, letter):
    items = holidays.lookup_moves(GSS, hertsmere_rows(rounds(day, letter), TODAY), TODAY)
    bins = [xmas_check.Bin(label, kind, {c.date for c in items if c.label == label}) for label, kind in
            (("Recycling", "recycling"), ("Refuse", "general"), ("Food", "food"), ("Green", "garden"))]
    assert xmas_check.check(bins, GSS, TODAY).sure
