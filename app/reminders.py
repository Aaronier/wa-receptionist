"""Appointment reminders, run every minute by a background thread.

WhatsApp rule: free text only reaches a customer within 24h of their last message.
Outside that window we need an approved template (tenant.reminder_template).
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from . import bookings as bk
from .db import Booking, Conversation, Message, ProcessedMessage, utcnow
from .tenants import TenantRegistry
from .whatsapp import Sender

log = logging.getLogger(__name__)


def send_due_reminders(registry: TenantRegistry, sender: Sender, sessions: sessionmaker,
                       now_utc: datetime) -> int:
    sent = 0
    with sessions() as s:
        for tenant in registry.all():
            window_end = now_utc + timedelta(minutes=tenant.reminder_minutes_before)
            due = s.scalars(select(Booking).where(
                Booking.tenant_id == tenant.id, Booking.status == "confirmed",
                Booking.reminder_status == "pending",
                Booking.start_at > now_utc, Booking.start_at <= window_end))
            for b in due:
                service = tenant.service(b.service_id)
                service_name = service.name if service else b.service_id
                when = bk.format_local(tenant, b.start_at)
                conv = s.scalar(select(Conversation).where(Conversation.tenant_id == tenant.id,
                                                           Conversation.wa_id == b.wa_id))
                in_window = bool(conv and conv.last_inbound_at
                                 and now_utc - conv.last_inbound_at < timedelta(hours=24))
                if in_window:
                    ok = sender.send_text(tenant, b.wa_id,
                                          f"Reminder: {b.customer_name}, your {service_name} at "
                                          f"{tenant.name} is at {when}. Booking code {b.code}. "
                                          "Reply here if you need to cancel.")
                elif tenant.reminder_template:
                    t = tenant.reminder_template
                    ok = sender.send_template(tenant, b.wa_id, t.name, t.language,
                                              [b.customer_name, service_name, when])
                else:
                    b.reminder_status = "skipped"
                    continue
                b.reminder_status = "sent" if ok else "failed"
                sent += int(ok)
        s.commit()
    return sent


def purge_old_data(sessions: sessionmaker, now_utc: datetime, retention_days: int) -> dict:
    """Delete chat messages, past bookings and idle conversations older than the retention
    period (promised on the /privacy page). Message-id dedupe records are kept for 7 days."""
    cutoff = now_utc - timedelta(days=retention_days)
    with sessions() as s:
        msgs = s.execute(delete(Message).where(Message.created_at < cutoff)).rowcount
        books = s.execute(delete(Booking).where(Booking.start_at < cutoff)).rowcount
        has_msgs = select(Message.id).where(Message.conversation_id == Conversation.id).exists()
        convs = s.execute(delete(Conversation).where(
            ~has_msgs,
            (Conversation.last_inbound_at.is_(None)) | (Conversation.last_inbound_at < cutoff),
        ).execution_options(synchronize_session=False)).rowcount
        s.execute(delete(ProcessedMessage).where(ProcessedMessage.created_at < now_utc - timedelta(days=7)))
        s.commit()
    if msgs or books or convs:
        log.info("Retention: deleted %s messages, %s bookings, %s conversations", msgs, books, convs)
    return {"messages": msgs, "bookings": books, "conversations": convs}


class ReminderThread(threading.Thread):
    def __init__(self, registry: TenantRegistry, sender: Sender, sessions: sessionmaker,
                 interval: int = 60, clock: Callable[[], datetime] = utcnow,
                 retention_days: int = 365):
        super().__init__(daemon=True, name="reminders")
        self.registry, self.sender, self.sessions = registry, sender, sessions
        self.interval, self.clock, self.retention_days = interval, clock, retention_days
        self.stop_event = threading.Event()
        self._last_purge: datetime | None = None

    def run(self) -> None:
        while not self.stop_event.wait(self.interval):
            now = self.clock()
            try:
                send_due_reminders(self.registry, self.sender, self.sessions, now)
            except Exception:  # keep the loop alive
                log.exception("reminder run failed")
            if self._last_purge is None or now - self._last_purge >= timedelta(hours=1):
                try:
                    purge_old_data(self.sessions, now, self.retention_days)
                    self._last_purge = now
                except Exception:
                    log.exception("retention purge failed")

    def stop(self) -> None:
        self.stop_event.set()
