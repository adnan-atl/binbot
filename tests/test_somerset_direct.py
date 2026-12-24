"""Somerset without a browser: the iTouchVision portal's encrypted endpoint (overrides.py).
The reply below is the one the portal gave for 7 Old Market Road, Bridgwater (Nov 2026)."""
import json
from datetime import date

import httpx
import pytest

from app.adapters.base import AdapterError, LookupInput, MissingInput, NoCollectionsForAddress
from app.adapters.overrides import ITOUCH_KEYS, ITOUCH_URL, itouch_crypt, somerset_direct
from app.adapters.registry import candidates

REAL_REPLY = {"collectionDay": [
    {"id": 48, "binType": "Rubbish Collection", "binColor": "#52595F", "description": "",
     "collectionDay": "18-11-2026"},
    {"id": 65, "binType": "Food Recycling", "binColor": "#0078BB", "description": "",
     "collectionDay": "11-11-2026"},
    {"id": 65, "binType": "Recycling Collection", "binColor": "#0078BB", "description": "",
     "collectionDay": "11-11-2026"}]}
# What the portal's own page sent for UPRN 10090857778, captured from the browser in Nov 2026
# (encrypted with the key it used then, now the second pair)
CAPTURED_HEADER = ("4e2e59840ac55505fd06ba509f871b87d186cd31d9fde634a9290dfb4d11ab6bff7bc96d4349e6"
                   "2a545487a876bfd4c2e7c0fe3e2754d4ce68c339bdda9963fe5f071441e16620b4d95d926ec48793"
                   "d7d606b70cc557465ec2ea80a55aefbbb6")


def _client(seen, reply=REAL_REPLY, raw=None, status=200):
    def handler(req: httpx.Request):
        assert str(req.url) == ITOUCH_URL and req.method == "GET"
        seen.append(json.loads(itouch_crypt(bytes.fromhex(req.headers["P_PARAMETER"]), False)))
        text = raw if raw is not None else itouch_crypt(json.dumps(reply).encode(), True).hex().upper()
        return httpx.Response(status, text=text)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_reads_each_bins_next_collection():
    seen = []
    items = somerset_direct(LookupInput(postcode="TA6 4AA", uprn="10090857778"), client=_client(seen))
    assert seen == [{"P_UPRN": "10090857778", "P_CLIENT_ID": 129, "P_COUNCIL_ID": 34493,
                     "P_LANG_CODE": "EN"}]
    assert [(i.label, i.date) for i in items] == [
        ("Rubbish Collection", date(2026, 11, 18)), ("Food Recycling", date(2026, 11, 11)),
        ("Recycling Collection", date(2026, 11, 11))]


def test_matches_what_the_portal_page_sends():
    assert json.loads(itouch_crypt(bytes.fromhex(CAPTURED_HEADER), False, ITOUCH_KEYS[1])) == {
        "P_UPRN": "10090857778", "P_CLIENT_ID": 129, "P_COUNCIL_ID": 34493, "P_LANG_CODE": "EN"}


def test_needs_a_uprn():
    with pytest.raises(MissingInput):
        somerset_direct(LookupInput(postcode="TA6 4AA", house_number="5"), client=_client([]))


def test_empty_list_is_no_collections():
    with pytest.raises(NoCollectionsForAddress):
        somerset_direct(LookupInput(postcode="TA6 4AA", uprn="1"),
                        client=_client([], reply={"collectionDay": []}))


def test_error_page_is_a_readable_error():
    with pytest.raises(AdapterError, match="HTTP 502, unreadable reply"):
        somerset_direct(LookupInput(postcode="TA6 4AA", uprn="1"),
                        client=_client([], raw="<html>Bad gateway</html>", status=502))


def test_goes_before_the_browser_scraper():
    mods = [s.module for s in candidates("E06000066", "Somerset")]
    assert mods[:2] == ["BinBotSomersetDirect", "SomersetCouncil"]
    assert candidates("E06000066", "Somerset")[0].requires == frozenset({"uprn"})


# The portal's reply for an address it has nothing for, captured on 13 Dec 2026 after
# iTouchVision changed its key (from the library's own tests)
REPLY_AFTER_KEY_CHANGE = "A18F875CCABA8811D74A781C40ADE0863BB4ABEC4DB3C3A2AA61A02A8A187F36"


def test_reads_replies_since_the_december_key_change():
    assert json.loads(itouch_crypt(bytes.fromhex(REPLY_AFTER_KEY_CHANGE), False)) == {"collectionDay": None}


def test_falls_back_to_the_other_key_if_the_portal_changes_back():
    asked = []

    def handler(req):
        asked.append(1)
        return httpx.Response(200, text=itouch_crypt(json.dumps(REAL_REPLY).encode(), True, ITOUCH_KEYS[1]).hex())
    c = httpx.Client(transport=httpx.MockTransport(handler))
    assert len(somerset_direct(LookupInput(postcode="TA6 4AA", uprn="10090857778"), client=c)) == 3
    assert len(asked) == 2


def test_an_error_page_is_only_asked_for_once():
    asked = []

    def handler(req):
        asked.append(1)
        return httpx.Response(200, text="<html>Sorry</html>")
    with pytest.raises(AdapterError, match="unreadable reply"):
        somerset_direct(LookupInput(postcode="TA6 4AA", uprn="1"),
                        client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert len(asked) == 1


def _december(*rows):
    reply = {"collectionDay": [{"binType": b, "collectionDay": d, **({"isRescheduled": m} if m else {})}
                               for b, d, m in rows]}
    return [(i.label, i.date, i.usual) for i in somerset_direct(
        LookupInput(postcode="TA6 4AA", uprn="1"), client=_client([], reply=reply))]


def test_a_date_the_portal_hasnt_moved_follows_the_councils_page():
    """24 Dec 2026: Tuesday's homes were still down for Tue 29 Dec. The page has them on Wed 30."""
    assert _december(("Rubbish Collection", "29-12-2026", None), ("Food Recycling", "07-01-2027", "false")) == [
        ("Rubbish Collection", date(2026, 12, 30), date(2026, 12, 29)),
        ("Food Recycling", date(2027, 1, 8), date(2027, 1, 7))]


def test_a_date_the_portal_has_moved_isnt_moved_twice():
    """Friday's homes on Mon 28 Dec, and Monday's on Tue 29."""
    assert _december(("Rubbish Collection", "28-12-2026", "true"), ("Food Recycling", "29-12-2026", "true")) == [
        ("Rubbish Collection", date(2026, 12, 28), None), ("Food Recycling", date(2026, 12, 29), None)]


def test_after_christmas_nothing_moves():
    assert _december(("Rubbish Collection", "12-01-2027", None)) == [
        ("Rubbish Collection", date(2027, 1, 12), None)]
