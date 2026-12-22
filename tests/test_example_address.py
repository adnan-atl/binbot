"""Nobody gets the library's example address's dates (Stroud, 22 Dec 2026)."""
from datetime import date

import httpx

from app.adapters.base import LookupInput
from app.adapters.overrides import OVERRIDES, stroud
from app.adapters.registry import load_specs
from app.adapters.ukbcd import example_address

PAGE = """<h2 id="rubbish-header">Bins, rubbish &amp; recycling</h2><ul class="list-group">
<li><h3>Next rubbish collection date</h3><p><strong>Wednesday 23 December 2026</strong></p></li>
<li><h3>Next recycling collection date</h3><p><strong>Wednesday 30 December 2026</strong></p></li>
<li><h3>Food waste collection</h3><p><strong>Same days as refuse &amp; recycling collections</strong></p></li>
<li><h3>Garden waste collection</h3><p>Garden Waste collections will recommence in February 2027.</p></li></ul>"""


def test_no_council_reads_a_fixed_homes_page():
    assert [s.module for s in load_specs().values() if example_address(s) and s.module not in OVERRIDES] == []


def test_the_homes_own_details_go_in_the_address():
    for gss in ("E07000082", "E08000004", "E07000197"):  # Stroud, Oldham, Stafford
        spec = load_specs()[gss]
        assert "{uprn}" in spec.url_template and "uprn" in spec.requires


def test_stroud_reads_this_homes_page_and_its_food_waste():
    def answer(req):
        assert req.url.params["uprn"] == "100" and req.url.params["postcode"] == "GL6 1AA"
        return httpx.Response(200, text=PAGE)

    items = stroud(LookupInput(postcode="GL6 1AA", uprn="100"), client=httpx.Client(transport=httpx.MockTransport(answer)))
    a, b = date(2026, 12, 23), date(2026, 12, 30)
    assert [(c.label, c.date) for c in items] == [("Rubbish", a), ("Recycling", b), ("Food waste", a), ("Food waste", b)]
