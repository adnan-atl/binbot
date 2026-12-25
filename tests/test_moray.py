"""Moray: this year's calendar and the next one's (adapters/moray.py)."""
from datetime import date

import httpx
import pytest

from app.adapters import moray
from app.adapters.base import AdapterError, LookupInput, NoCollectionsForAddress, RawCollection

HOMES = {"00000010": "10 Mill Lane, Elgin", "00000001": "1 Mill Lane, Elgin", "00000011": "1A Mill Lane, Elgin",
         "00000020": "Rose Cottage, Mill Lane, Elgin"}


def _year(**months):
    return "".join(
        f'<div class="month-container"><div class="month-header"><h2>{name}</h2></div><div class="days-container">'
        '<div class="day-name">M</div><div class="blank"></div>'
        + "".join(f'<div class="day-{n} {letters}">{n}</div>' for n, letters in marked.items()) + "</div></div>"
        for name, marked in months.items())


THIS = _year(December={7: "GPC", 14: "B", 25: ""})
NEXT = _year(January={5: "GO", 11: "B", 12: ""})


def _run(today, house="1", pages=None):
    pages = {2026: THIS, 2027: NEXT} if pages is None else pages
    asked = []

    def council(req):
        asked.append(req.url.path)
        if req.url.path == "/refuse_roads.php":
            return httpx.Response(200, text="".join(
                f'<a href="disp_bins.php?id={i}">{a}</a>' for i, a in HOMES.items()))
        asked[-1] += "?" + req.url.params["id"]
        page = pages.get(int(req.url.path[5:9]))
        return page if isinstance(page, httpx.Response) else httpx.Response(200 if page else 404, text=page or "")

    got = moray.fetch(LookupInput(postcode="IV30 9ZZ", house_number=house), today=today,
                      client=httpx.Client(transport=httpx.MockTransport(council)))
    return got, asked


def test_christmas_day_with_nothing_left_this_year_gives_januarys():
    got, asked = _run(date(2026, 12, 25))
    assert got == [RawCollection("Green Bin", date(2027, 1, 5)), RawCollection("Glass Container", date(2027, 1, 5)),
                   RawCollection("Brown Bin", date(2027, 1, 11))]
    assert asked[1:] == ["/cal_2026_view.php?00000001", "/cal_2027_view.php?00000001"]


def test_both_years_in_order_and_only_one_page_before_november():
    got, _ = _run(date(2026, 12, 10))
    assert [(c.label, c.date) for c in got][:2] == [("Brown Bin", date(2026, 12, 14)), ("Green Bin", date(2027, 1, 5))]
    assert _run(date(2026, 10, 31))[1][1:] == ["/cal_2026_view.php?00000001"]


def test_next_year_not_out_yet():
    assert [c.date for c in _run(date(2026, 12, 10), pages={2026: THIS})[0]] == [date(2026, 12, 14)]
    with pytest.raises(NoCollectionsForAddress):
        _run(date(2026, 12, 25), pages={2026: THIS})


def test_a_fault_on_next_years_page_isnt_taken_for_no_days():
    with pytest.raises(AdapterError) as e:
        _run(date(2026, 12, 25), pages={2026: THIS, 2027: httpx.Response(500)})
    assert not isinstance(e.value, NoCollectionsForAddress)


@pytest.mark.parametrize("house, home", [("1", "00000001"), ("10", "00000010"), ("1a", "00000011"),
                                         ("ROSE COTTAGE", "00000020")])
def test_picks_the_home_not_the_first_one_starting_with_that_number(house, home):
    assert _run(date(2026, 12, 10), house)[1][1].endswith(home)


@pytest.mark.parametrize("house", ["99", "", None])
def test_an_address_it_doesnt_know(house):
    with pytest.raises(AdapterError, match="not in Moray's list"):
        _run(date(2026, 12, 10), house)
