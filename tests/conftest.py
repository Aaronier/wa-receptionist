import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.db import Base, make_session_factory  # noqa: E402
from app.tenants import TenantRegistry  # noqa: E402
from app.whatsapp import RecordingSender  # noqa: E402

# Tuesday 8 Dec 2026, 09:00 in Kumasi (Africa/Accra = UTC+0)
NOW = datetime(2026, 12, 8, 9, 0)
CUSTOMER = "233241112222"
STAFF = "233200000000"
APP_SECRET = "test-secret"


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def registry():
    reg = TenantRegistry.from_dir(ROOT / "tenants")
    t = reg.get("st-marys")
    t.whatsapp.phone_number_id = "PNID123"
    t.staff_numbers = [STAFF]
    return TenantRegistry(reg.all())


@pytest.fixture
def tenant(registry):
    return registry.get("st-marys")


TEST_DB = os.environ.get("TEST_DATABASE_URL")  # e.g. postgresql+psycopg://... to test on Postgres


def _fresh_db(url: str):
    factory = make_session_factory(url)
    Base.metadata.drop_all(factory.kw["bind"])
    Base.metadata.create_all(factory.kw["bind"])
    return factory


@pytest.fixture
def sessions(tmp_path):
    return _fresh_db(TEST_DB) if TEST_DB else make_session_factory(f"sqlite:///{tmp_path}/test.db")


@pytest.fixture
def sender():
    return RecordingSender()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def settings(tmp_path):
    url = TEST_DB or f"sqlite:///{tmp_path}/app.db"
    if TEST_DB:
        _fresh_db(TEST_DB)
    return Settings(database_url=url, verify_token="vt",
                    app_secret=APP_SECRET, admin_key="adm", scheduler_enabled=False)
