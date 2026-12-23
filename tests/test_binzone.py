"""South Oxfordshire and Vale of White Horse give the day with no year. On 23 Dec 2026 somebody in
South Oxfordshire was told Monday 4 January for a bin their council had down for Tuesday 5 January."""
from datetime import date

import httpx
import pytest
from sqlalchemy import select

from app.adapters import binzone
from app.adapters.base import AdapterError, LookupInput, MissingInput, NoCollectionsForAddress
from app.models import BinType, Council, User, UserBinSetting
from app.services.schedule import get_or_create_bin_type, plain_label

LATE = "Your usual collection day is different this week"
NOTE = "No garden waste collection due to Christmas"


def _page(*boxes):
    return "".join("<div class='binextra'>" + "".join(f"<p>{s}</p>" for s in box) + "</div>" for box in boxes)


CHRISTMAS = _page((LATE, "Tuesday 29 December -", "green bin, textiles and food bin", NOTE),
                  (LATE, "Tuesday 5 January -", "grey bin, small electrical items and food bin", NOTE))


def _said(html, today):
    return [(c.label, c.date.isoformat()) for c in binzone.visits(html, today)]


def test_january_seen_from_december():
    assert _said(CHRISTMAS, date(2026, 12, 23)) == [
        ("Green bin", "2026-12-29"), ("Textiles", "2026-12-29"), ("Food bin", "2026-12-29"),
        ("Grey bin", "2027-01-05"), ("Small electrical items", "2027-01-05"), ("Food bin", "2027-01-05")]


def test_december_seen_from_january_has_gone_and_isnt_a_year_away():
    assert _said(CHRISTMAS, date(2027, 1, 2)) == [
        ("Grey bin", "2027-01-05"), ("Small electrical items", "2027-01-05"), ("Food bin", "2027-01-05")]
    with pytest.raises(AdapterError):  # never a guess
        binzone.visits(CHRISTMAS, date(2027, 1, 7))


def test_earlier_this_fortnight_comes_round_again():
    page = _page(("Friday 5 March -", "green bin and food bin"), ("Friday 12 March -", "grey bin and food bin"))
    assert _said(page, date(2027, 3, 8)) == [
        ("Grey bin", "2027-03-12"), ("Food bin", "2027-03-12"), ("Green bin", "2027-03-19"), ("Food bin", "2027-03-19")]
    # Two weeks on is Good Friday's week: only the page knows that one
    page = _page(("Friday 12 March -", "grey bin"), ("Friday 19 March -", "green bin"))
    assert _said(page, date(2027, 3, 15)) == [("Green bin", "2027-03-19")]


@pytest.mark.parametrize("module, tag", [("SouthOxfordshireCouncil", "SOUTH"), ("ValeofWhiteHorseCouncil", "VALE")])
def test_the_home_is_asked_for_by_its_uprn(module, tag):
    asked = []
    http = httpx.Client(transport=httpx.MockTransport(lambda r: asked.append(r) or httpx.Response(200, text=CHRISTMAS)))
    assert len(binzone.fetch(module, LookupInput("OX11 9ZZ", uprn="000123"), client=http, today=date(2026, 12, 23))) == 6
    assert f"SVBINZONE={tag}%3AUPRN%40123" in asked[-1].headers["cookie"] and "cookie" not in asked[0].headers
    empty = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<p>Sorry</p>")))
    with pytest.raises(NoCollectionsForAddress):
        binzone.fetch(module, LookupInput("OX11 9ZZ", uprn="1"), client=empty)
    with pytest.raises(MissingInput):
        binzone.fetch(module, LookupInput("OX11 9ZZ"), client=empty)


def test_a_bin_saved_with_the_note_in_its_name_is_the_same_bin(db):
    council = Council(gss_code="E07000179", name="South Oxfordshire")
    db.add(council)
    db.flush()
    old = "Food bin no garden waste collection due to christmas"
    assert plain_label(old) == "Food bin"
    bt = BinType(council_id=council.id, council_label=old, category="food")
    user = User(referral_code="BINZONE1")
    db.add_all([bt, user])
    db.flush()
    db.add(UserBinSetting(user_id=user.id, bin_type_id=bt.id, label=old, category="food", enabled=True))
    db.flush()
    assert get_or_create_bin_type(db, council, "Food bin").id == bt.id
    assert db.scalar(select(UserBinSetting.label).where(UserBinSetting.user_id == user.id)) == "Food bin"
    assert get_or_create_bin_type(db, council, "Food bin").id == bt.id
