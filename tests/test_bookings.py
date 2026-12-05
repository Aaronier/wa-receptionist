from datetime import date, timedelta

import pytest

from app import bookings as bk
from tests.conftest import CUSTOMER, NOW

TUE = date(2026, 12, 8)
SAT = date(2026, 12, 12)
SUN = date(2026, 12, 13)


def test_slots_respect_opening_hours_and_lead_time(sessions, tenant):
    with sessions() as s:
        slots = bk.free_slots(s, tenant, "gp", TUE, NOW)
    # now 09:00, 30 min lead -> first slot 09:30; closes 20:00 with 30-min slots -> last 19:30
    assert slots[0] == "09:30" and slots[-1] == "19:30"
    assert "09:00" not in slots


def test_saturday_short_day_and_sunday_closed(sessions, tenant):
    with sessions() as s:
        assert bk.free_slots(s, tenant, "gp", SAT, NOW)[-1] == "13:30"
        assert bk.free_slots(s, tenant, "gp", SUN, NOW) == []


def test_capacity_two_per_slot(sessions, tenant):
    with sessions() as s:
        bk.create_booking(s, tenant, CUSTOMER, "gp", TUE, "14:00", "Ama Mensah", NOW)
        assert "14:00" in bk.free_slots(s, tenant, "gp", TUE, NOW)
        bk.create_booking(s, tenant, "233249999999", "gp", TUE, "14:00", "Kofi Boateng", NOW)
        assert "14:00" not in bk.free_slots(s, tenant, "gp", TUE, NOW)
        with pytest.raises(bk.BookingError):
            bk.create_booking(s, tenant, "233248888888", "gp", TUE, "14:00", "Yaw Asante", NOW)


def test_walk_in_service_cannot_be_booked(sessions, tenant):
    with sessions() as s, pytest.raises(bk.BookingError, match="walk-in"):
        bk.free_slots(s, tenant, "lab", TUE, NOW)


def test_past_and_too_far_dates_rejected(sessions, tenant):
    with sessions() as s:
        with pytest.raises(bk.BookingError):
            bk.free_slots(s, tenant, "gp", TUE - timedelta(days=1), NOW)
        with pytest.raises(bk.BookingError):
            bk.free_slots(s, tenant, "gp", TUE + timedelta(days=30), NOW)


def test_invalid_time_rejected(sessions, tenant):
    with sessions() as s, pytest.raises(bk.BookingError):
        bk.create_booking(s, tenant, CUSTOMER, "gp", TUE, "14:10", "Ama Mensah", NOW)


def test_cancel_frees_slot_and_only_owner_can_cancel(sessions, tenant):
    with sessions() as s:
        b = bk.create_booking(s, tenant, CUSTOMER, "dental", TUE, "10:15", "Ama Mensah", NOW)
        assert b.code.startswith("SM-")
        assert "10:15" not in bk.free_slots(s, tenant, "dental", TUE, NOW)
        with pytest.raises(bk.BookingError):
            bk.cancel_booking(s, tenant, "233240000000", b.code)
        bk.cancel_booking(s, tenant, CUSTOMER, b.code.lower())
        assert "10:15" in bk.free_slots(s, tenant, "dental", TUE, NOW)
