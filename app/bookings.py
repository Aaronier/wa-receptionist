"""Slot calculation and booking logic.

The AI never decides which times are free or what things cost: it calls these
functions, and these functions read the tenant config and the bookings table.
"""
from __future__ import annotations

import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import Booking
from .tenants import Service, Tenant

# The app runs as ONE process (one uvicorn worker), so a process lock is enough
# to stop two customers grabbing the last place in a slot at the same moment.
_booking_lock = threading.Lock()
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


class BookingError(Exception):
    """A problem the customer should be told about (slot taken, closed, ...)."""


def to_utc_naive(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def local_now(tenant: Tenant, now_utc: datetime) -> datetime:
    return now_utc.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tenant.timezone))


def format_local(tenant: Tenant, start_utc: datetime) -> str:
    dt = local_now(tenant, start_utc)
    return dt.strftime("%a %d %b %Y, %H:%M")


def _check_day(tenant: Tenant, day: date, now_utc: datetime) -> None:
    today = local_now(tenant, now_utc).date()
    if day < today:
        raise BookingError("That date is in the past.")
    if day > today + timedelta(days=tenant.booking_horizon_days):
        raise BookingError(f"Bookings can only be made up to {tenant.booking_horizon_days} days ahead.")


def _get_service(tenant: Tenant, service_id: str) -> Service:
    service = tenant.service(service_id)
    if service is None:
        raise BookingError(f"Unknown service '{service_id}'. Valid ids: {[s.id for s in tenant.services]}")
    if not service.bookable:
        raise BookingError(f"'{service.name}' cannot be booked in advance (walk-in only).")
    return service


def free_slots(session: Session, tenant: Tenant, service_id: str, day: date,
               now_utc: datetime) -> list[str]:
    """Return free start times ("HH:MM", local time) for a service on a day."""
    service = _get_service(tenant, service_id)
    _check_day(tenant, day, now_utc)
    hours = tenant.hours_for(day)
    if hours is None:
        return []
    tz = ZoneInfo(tenant.timezone)
    start = datetime.combine(day, hours[0], tz)
    end = datetime.combine(day, hours[1], tz)
    step = timedelta(minutes=service.duration_min)
    earliest = now_utc + timedelta(minutes=tenant.min_lead_minutes)

    rows = session.execute(
        select(Booking.start_at, func.count())
        .where(Booking.tenant_id == tenant.id,
               Booking.service_id == service.id,
               Booking.status == "confirmed",
               Booking.start_at >= to_utc_naive(start),
               Booking.start_at < to_utc_naive(end))
        .group_by(Booking.start_at)
    ).all()
    taken = {r[0]: r[1] for r in rows}

    result = []
    t = start
    while t + step <= end:
        t_utc = to_utc_naive(t)
        if t_utc >= earliest and taken.get(t_utc, 0) < service.capacity:
            result.append(t.strftime("%H:%M"))
        t += step
    return result


def _new_code(session: Session, tenant: Tenant) -> str:
    while True:
        code = f"{tenant.booking_prefix}-" + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
        if session.scalar(select(Booking.id).where(Booking.code == code)) is None:
            return code


def create_booking(session: Session, tenant: Tenant, wa_id: str, service_id: str,
                   day: date, hhmm: str, customer_name: str, now_utc: datetime,
                   notes: str = "") -> Booking:
    customer_name = (customer_name or "").strip()
    if len(customer_name) < 2:
        raise BookingError("A customer name is required.")
    service = _get_service(tenant, service_id)
    with _booking_lock:
        if hhmm not in free_slots(session, tenant, service.id, day, now_utc):
            raise BookingError("That time is not available. Check free slots again.")
        tz = ZoneInfo(tenant.timezone)
        start_local = datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(), tz)
        booking = Booking(
            tenant_id=tenant.id, code=_new_code(session, tenant), wa_id=wa_id,
            customer_name=customer_name[:200], service_id=service.id,
            start_at=to_utc_naive(start_local), notes=notes[:1000],
        )
        session.add(booking)
        session.commit()
        return booking


def upcoming_bookings(session: Session, tenant: Tenant, wa_id: str, now_utc: datetime) -> list[Booking]:
    return list(session.scalars(
        select(Booking).where(Booking.tenant_id == tenant.id, Booking.wa_id == wa_id,
                              Booking.status == "confirmed", Booking.start_at >= now_utc)
        .order_by(Booking.start_at)
    ))


def bookings_on(session: Session, tenant: Tenant, day: date) -> list[Booking]:
    tz = ZoneInfo(tenant.timezone)
    start = to_utc_naive(datetime.combine(day, datetime.min.time(), tz))
    end = start + timedelta(days=1)
    return list(session.scalars(
        select(Booking).where(Booking.tenant_id == tenant.id, Booking.status == "confirmed",
                              Booking.start_at >= start, Booking.start_at < end)
        .order_by(Booking.start_at)))


def cancel_booking(session: Session, tenant: Tenant, wa_id: str, code: str) -> Booking:
    booking: Optional[Booking] = session.scalar(
        select(Booking).where(Booking.tenant_id == tenant.id,
                              Booking.code == code.strip().upper()))
    # Customers can only cancel their own bookings.
    if booking is None or booking.wa_id != wa_id:
        raise BookingError("No booking with that code was found for this number.")
    if booking.status != "confirmed":
        raise BookingError("That booking is already cancelled.")
    booking.status = "cancelled"
    session.commit()
    return booking
