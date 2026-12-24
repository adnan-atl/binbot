import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["DEMO_MODE"] = "true"
os.environ["MESSAGE_PROVIDER"] = "stub"
os.environ["RATE_LIMITS"] = "false"  # test_guard.py turns them on where it needs them
os.environ["BRAND_NAME"] = "Binny"  # tests pin a fixed name; the product default lives in config.py

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core import db as dbmod  # noqa: E402
from app.core.config import get_settings  # noqa: E402
import app.models  # noqa: E402,F401
from app.main import app as fastapi_app  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db():
    get_settings.cache_clear()
    dbmod.reset_engine()
    dbmod.Base.metadata.create_all(dbmod.get_engine())
    yield
    dbmod.Base.metadata.drop_all(dbmod.get_engine())


@pytest.fixture
def client():
    return TestClient(fastapi_app)


@pytest.fixture
def db():
    s = dbmod.session_factory()()
    yield s
    s.close()


@pytest.fixture
def midday(monkeypatch):
    """Pin the reminders clock to 12:00 today. Tests that read the 'next up' message or the
    welcome otherwise fail after 7pm on the evening before a collection, when tomorrow's
    reminder time has already passed (the app is right; the test assumed daytime)."""
    from datetime import datetime as real_dt

    from app.services import reminders

    class Midday(real_dt):
        @classmethod
        def now(cls, tz=None):
            n = real_dt.now(tz)
            return n.replace(hour=12, minute=0, second=0, microsecond=0)

    monkeypatch.setattr(reminders, "datetime", Midday)


@pytest.fixture(autouse=True)
def _no_page_for_the_demo_council(monkeypatch):
    """What Hackney does at Christmas is nothing to do with most tests that borrow its postcodes."""
    from app.services import holidays
    from app.services.demo import demo_postcode

    real, demo = holidays._table(), demo_postcode("E8 3PB").gss_code
    monkeypatch.setattr(holidays, "_table", lambda: {g: e for g, e in real.items() if g != demo})


@pytest.fixture(autouse=True)
def _no_christmas_lists(monkeypatch):
    """22-31 Dec the welcome ends with the road's Christmas bins (services/xmas_lists.py). Every
    other test is about an ordinary day, whatever day it's run on."""
    from datetime import date

    from app.services import xmas_lists

    monkeypatch.setattr(xmas_lists, "_today", lambda: date(2026, 12, 10))


@pytest.fixture(autouse=True)
def _no_christmas_weeks(monkeypatch):
    """Over Christmas we don't carry a round on unless the council's page says when its bins go
    (holidays.says_when). The same here: an ordinary week, whatever day it's run on."""
    from datetime import date

    from app.services import holidays

    monkeypatch.setattr(holidays, "CHANGES", (date(2020, 1, 1), date(2020, 1, 1)))


@pytest.fixture(autouse=True)
def _nobody_looks_up_a_councils_address(monkeypatch):
    """Whether a supplier is down is asked of the real internet (services/jobs.supplier_down)."""
    from app.services import jobs

    monkeypatch.setattr(jobs, "_leads_to", lambda host, target: False)


@pytest.fixture(autouse=True)
def _every_day_is_sure(monkeypatch):
    """The demo homes' made-up days don't fit any council's real page, so from 22 December to 9 January their
    reminders would all say they aren't confirmed. test_doubts.py asks the real thing."""
    from app.services import doubts

    monkeypatch.setattr(doubts, "nobody_knows", lambda *a: False)
