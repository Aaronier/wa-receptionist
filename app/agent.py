"""The receptionist: turns one incoming WhatsApp message into a reply.

The bot runs every conversation itself. Staff are only informed (alerts); they never
have to answer for a chat to continue. The bot goes quiet in a chat ONLY when a staff
member actively types to that customer (WhatsApp Business app or /r command), and it
resumes automatically after STAFF_TAKEOVER_MINUTES of staff silence.

Order of checks for every message:
  1. A staff member is typing in this chat right now   -> stay silent
  2. Not a text message (voice note, photo, ...)      -> fixed reply
  3. Emergency keyword (clinics)                       -> fixed emergency reply + staff alert, no AI
  4. Otherwise                                         -> AI with tools
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from . import bookings as bk
from .config import Settings
from .db import Conversation, Message, utcnow
from .llm import LLM, LLMError, ToolSpec
from .tenants import WEEKDAYS, Tenant
from .whatsapp import Sender

log = logging.getLogger(__name__)

UNSUPPORTED_MEDIA_REPLY = ("Sorry, I can only read text messages for now. "
                           "Please type your question and I'll help you.")
ERROR_REPLY = ("Sorry, I'm having a technical problem right now. "
               "A member of our staff will get back to you shortly.")
ALERT_DEFAULT_REPLY = ("Thank you. I've passed this on to our team and they will contact you. "
                       "Is there anything else I can help you with?")

TOOLS = [
    ToolSpec("get_free_slots",
             "List free appointment/booking start times for one service on one date. "
             "Always call this before offering times; never guess times.",
             {"type": "object", "properties": {
                 "service_id": {"type": "string", "description": "id of the service from the services list"},
                 "date": {"type": "string", "description": "YYYY-MM-DD"}},
              "required": ["service_id", "date"]}),
    ToolSpec("create_booking",
             "Book a slot. Only call after the customer has clearly confirmed service, date, time and name.",
             {"type": "object", "properties": {
                 "service_id": {"type": "string"},
                 "date": {"type": "string", "description": "YYYY-MM-DD"},
                 "time": {"type": "string", "description": "HH:MM, must be one of the free slots"},
                 "customer_name": {"type": "string", "description": "full name of the person the booking is for"},
                 "notes": {"type": "string", "description": "optional short note, e.g. party size or room type"}},
              "required": ["service_id", "date", "time", "customer_name"]}),
    ToolSpec("list_my_bookings",
             "List this customer's upcoming confirmed bookings (with their booking codes).",
             {"type": "object", "properties": {}}),
    ToolSpec("cancel_booking",
             "Cancel one of this customer's bookings by its booking code. Confirm with the customer first.",
             {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}),
    ToolSpec("alert_staff",
             "Send a note to the staff WITHOUT leaving the chat - you keep talking to the customer. "
             "Use only when a person must act: the customer insists on speaking to a person, makes a complaint, "
             "or asks something not covered by the business information that staff must answer later "
             "(insurance details, refunds, test results, special requests). Do NOT use it for things you can "
             "answer or do yourself (prices, hours, location, bookings, cancellations).",
             {"type": "object", "properties": {
                 "reason": {"type": "string", "description": "one-line summary for staff, incl. what the customer needs"},
                 "callback_requested": {"type": "boolean", "description": "true if the customer wants a call/reply from a person"}},
              "required": ["reason"]}),
]


def build_system_prompt(tenant: Tenant, now_utc: datetime) -> str:
    now = bk.local_now(tenant, now_utc)
    days = []
    for i in range(tenant.booking_horizon_days + 1):
        d = now.date() + timedelta(days=i)
        hours = tenant.hours_for(d)
        label = "today" if i == 0 else ("tomorrow" if i == 1 else "")
        span = f"{hours[0]:%H:%M}-{hours[1]:%H:%M}" if hours else "CLOSED"
        days.append(f"- {d.isoformat()} {d:%A}{' ' + label if label else ''}: {span}")

    services = []
    for s in tenant.services:
        line = f"- id `{s.id}`: {s.name}"
        if s.price:
            line += f" | price: {s.price}"
        line += " | bookable" if s.bookable else " | walk-in only, cannot be booked"
        if s.description:
            line += f" | {s.description}"
        services.append(line)

    clinic_rules = ""
    if tenant.business_type == "clinic":
        clinic_rules = """
MEDICAL SAFETY (strict):
- You are a receptionist, not a health worker. Never diagnose, never suggest medicines or doses,
  never interpret symptoms or test results, never say a symptom is or isn't serious.
- If someone describes symptoms, say you can't give medical advice, offer the earliest appointment,
  and tell them that if they feel very unwell or it gets worse they should come to the facility
  or go to the nearest emergency unit immediately.
- Never ask for more medical detail than a short reason for the visit.
"""

    return f"""You are the WhatsApp receptionist for {tenant.name}. You help customers with questions about
this business and with bookings. Today is {now:%A %d %B %Y}, current local time {now:%H:%M} ({tenant.timezone}).

STYLE
- WhatsApp style: short, friendly, clear. Usually 1-4 short lines. Use simple English.
- If the customer writes in Twi or Pidgin, you may reply simply in the same language, but if unsure use English.
- Ask for one thing at a time.

SCOPE
- Only talk about {tenant.name}: services, prices, opening hours, location, bookings.
- Politely decline anything unrelated (general questions, homework, news, chatting about other topics).
- Use ONLY the business information below. Never invent prices, services, times, staff names or policies.
- YOU run this conversation from start to finish. Never say you are transferring the chat or that
  someone will "take over". Never tell the customer to wait for staff before you continue.
- If you don't have an answer: say so honestly, call alert_staff so the team can follow up,
  tell the customer the team will contact them, and keep helping (e.g. offer a booking or answer
  their other questions).
- If the customer is upset: apologise, help with what you can, and alert_staff.

BOOKINGS
- To book you need: service, date, time, full name. The customer's phone number is already known.
- Always call get_free_slots before offering times. Offer at most 4 times.
- Before calling create_booking, repeat the details and ask the customer to confirm (e.g. "Shall I book it?").
- After booking, give the booking code, date, time and price (if known), and say they can cancel by message.
- Dates: resolve "today", "tomorrow", weekdays using the calendar below and pass YYYY-MM-DD.
{clinic_rules}
BUSINESS INFORMATION
Name: {tenant.name}
Address: {tenant.address or "-"}
Map link: {tenant.maps_link or "-"}
Phone: {tenant.phone or "-"}

Opening calendar (bookable range):
{chr(10).join(days)}

Services:
{chr(10).join(services) or "-"}

FAQ / other information:
{tenant.faq.strip() or "-"}

{tenant.extra_instructions.strip()}
""".strip()


def _history_for_llm(messages: list[Message], limit: int) -> list[dict]:
    """Last N user/assistant messages, merged so roles alternate and it starts with 'user'."""
    hist: list[dict] = []
    for m in messages[-limit:]:
        if m.role not in ("user", "assistant"):
            continue
        if hist and hist[-1]["role"] == m.role:
            hist[-1]["content"] += "\n" + m.text
        else:
            hist.append({"role": m.role, "content": m.text})
    while hist and hist[0]["role"] != "user":
        hist.pop(0)
    return hist


def matches_emergency(tenant: Tenant, text: str) -> bool:
    if not tenant.emergency.enabled:
        return False
    low = text.lower()
    return any(re.search(r"(?<!\w)" + re.escape(k.lower()) + r"(?!\w)", low)
               for k in tenant.emergency.keywords)


class Receptionist:
    def __init__(self, settings: Settings, llm: LLM, sender: Sender, sessions: sessionmaker,
                 clock: Callable[[], datetime] = utcnow, fallback_llm: Optional[LLM] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.settings, self.llm, self.sender, self.sessions, self.clock = (
            settings, llm, sender, sessions, clock)
        self.fallback_llm, self.sleep = fallback_llm, sleep

    def _answer(self, tenant: Tenant, system: str, history: list[dict], executor,
                state: dict) -> Optional[str]:
        """Ask the main model (3 tries with backoff), then the fallback model (2 tries).
        Never retries once a booking/cancel/alert went through, so nothing happens twice."""
        plan = [(self.llm, "main", 0.0), (self.llm, "main", 1.5), (self.llm, "main", 4.0)]
        if self.fallback_llm is not None:
            plan += [(self.fallback_llm, "fallback", 0.0), (self.fallback_llm, "fallback", 2.0)]
        for i, (llm, label, wait) in enumerate(plan, 1):
            if state["actions"]:
                return None  # an action already happened in a failed attempt: don't repeat it
            if wait:
                self.sleep(wait)
            try:
                return llm.run(system, history, TOOLS, executor)
            except Exception as exc:  # never leave the customer without a reply
                log.warning("LLM attempt %s (%s model) failed for tenant %s: %s",
                            i, label, tenant.id, str(exc)[:300])
        return None

    # ---- helpers -----------------------------------------------------------------
    def notify_staff(self, tenant: Tenant, text: str) -> None:
        for number in tenant.staff_numbers:
            if tenant.staff_alert_template:
                t = tenant.staff_alert_template
                self.sender.send_template(tenant, number, t.name, t.language, [text])
            else:
                # Free text only arrives if this staff number messaged the business
                # number in the last 24h. Configure staff_alert_template for reliability.
                self.sender.send_text(tenant, number, text)

    def _conversation(self, s: Session, tenant: Tenant, wa_id: str, name: str) -> Conversation:
        conv = s.scalar(select(Conversation).where(Conversation.tenant_id == tenant.id,
                                                   Conversation.wa_id == wa_id))
        if conv is None:
            conv = Conversation(tenant_id=tenant.id, wa_id=wa_id, profile_name=name or "")
            s.add(conv)
            s.flush()
        elif name and conv.profile_name != name:
            conv.profile_name = name
        return conv

    def _staff_takeover(self, conv: Conversation, now: datetime) -> None:
        minutes = self.settings.staff_takeover_minutes
        conv.human_until = now + timedelta(minutes=minutes) if minutes > 0 else None

    def _reply(self, s: Session, tenant: Tenant, conv: Conversation, text: str) -> None:
        self.sender.send_text(tenant, conv.wa_id, text)
        s.add(Message(conversation_id=conv.id, role="assistant", text=text))

    # ---- staff side ------------------------------------------------------------------
    def handle_echo(self, tenant: Tenant, customer_wa_id: str, text: str) -> None:
        """Staff typed to a customer in the WhatsApp Business app (coexistence):
        record it and keep the bot quiet in that chat for a while."""
        now = self.clock()
        with self.sessions() as s:
            conv = self._conversation(s, tenant, customer_wa_id, "")
            self._staff_takeover(conv, now)
            s.add(Message(conversation_id=conv.id, role="assistant", text=text or "[staff message]"))
            s.commit()

    def handle_staff(self, tenant: Tenant, staff_wa_id: str, text: str) -> None:
        """Commands staff can send from their own WhatsApp to the business number
        (for numbers without coexistence):
          /r <number> <message>   reply to a customer as the business
          /bot <number>           give the chat back to the bot
          /today                  list today's bookings
        """
        now = self.clock()
        parts = text.strip().split(maxsplit=2)
        cmd = parts[0].lower() if parts else ""
        help_text = ("Staff commands:\n/r <number> <message> - reply to a customer\n"
                     "/bot <number> - give the chat back to the bot\n/today - today's bookings")

        def norm(n: str) -> str:
            return re.sub(r"\D", "", n)

        with self.sessions() as s:
            if cmd == "/r" and len(parts) == 3:
                customer = norm(parts[1])
                conv = self._conversation(s, tenant, customer, "")
                in_window = conv.last_inbound_at and now - conv.last_inbound_at < timedelta(hours=24)
                if not in_window:
                    self.sender.send_text(tenant, staff_wa_id,
                                          f"Can't send: +{customer} hasn't written in the last 24h "
                                          "(WhatsApp rule). Please call them instead.")
                    return
                self.sender.send_text(tenant, customer, parts[2])
                s.add(Message(conversation_id=conv.id, role="assistant", text=parts[2]))
                self._staff_takeover(conv, now)
                s.commit()
                self.sender.send_text(tenant, staff_wa_id, f"Sent to +{customer}.")
            elif cmd == "/bot" and len(parts) >= 2:
                customer = norm(parts[1])
                conv = self._conversation(s, tenant, customer, "")
                conv.human_until = None
                s.commit()
                self.sender.send_text(tenant, staff_wa_id, f"Bot is answering +{customer} again.")
            elif cmd == "/today":
                today = bk.local_now(tenant, now).date()
                rows = [b for b in bk.bookings_on(s, tenant, today)]
                if not rows:
                    msg = "No bookings today."
                else:
                    msg = "Today's bookings:\n" + "\n".join(
                        f"{bk.local_now(tenant, b.start_at):%H:%M} {b.customer_name} - "
                        f"{tenant.service(b.service_id).name if tenant.service(b.service_id) else b.service_id}"
                        f" ({b.code})" for b in rows)
                self.sender.send_text(tenant, staff_wa_id, msg)
            else:
                self.sender.send_text(tenant, staff_wa_id, help_text)

    # ---- main entry ----------------------------------------------------------------
    def handle(self, tenant: Tenant, wa_id: str, profile_name: str, msg_type: str, text: str) -> None:
        if wa_id in tenant.staff_numbers and text.startswith("/"):
            return self.handle_staff(tenant, wa_id, text)
        now = self.clock()
        with self.sessions() as s:
            conv = self._conversation(s, tenant, wa_id, profile_name)
            conv.last_inbound_at = now
            s.add(Message(conversation_id=conv.id, role="user",
                          text=text if text else f"[{msg_type} message]"))
            s.commit()

            if conv.human_until and conv.human_until > now:
                s.commit()
                return  # a staff member is typing in this chat right now

            if not text:
                self._reply(s, tenant, conv, UNSUPPORTED_MEDIA_REPLY)
                s.commit()
                return

            if matches_emergency(tenant, text):
                self._reply(s, tenant, conv, tenant.emergency.message)
                self.notify_staff(tenant, f"URGENT message from +{wa_id} ({conv.profile_name}): {text}")
                s.commit()
                return

            history = _history_for_llm(
                list(s.scalars(select(Message).where(Message.conversation_id == conv.id)
                               .order_by(Message.id))),
                self.settings.history_messages)
            state = {"alerted": False, "actions": []}
            executor = self._make_executor(s, tenant, conv, now, state)
            system = build_system_prompt(tenant, now)
            answer = self._answer(tenant, system, history, executor, state)
            if answer is None:
                if state["actions"]:
                    # The AI failed after doing something: confirm it with fixed text.
                    self._reply(s, tenant, conv, "\n".join(state["actions"]) +
                                "\nIs there anything else I can help you with?")
                    s.commit()
                    return
                self._reply(s, tenant, conv, ERROR_REPLY)
                self.notify_staff(tenant, f"Bot error - customer +{wa_id} ({conv.profile_name}) did not get "
                                          f"a proper answer. Last message: {text}")
                s.commit()
                return

            if not answer:
                answer = ALERT_DEFAULT_REPLY if state["alerted"] else ERROR_REPLY
            self._reply(s, tenant, conv, answer)
            s.commit()

    # ---- tools -----------------------------------------------------------------------
    def _make_executor(self, s: Session, tenant: Tenant, conv: Conversation, now: datetime,
                       state: dict):
        def ok(**data) -> str:
            return json.dumps({"ok": True, **data}, ensure_ascii=False)

        def err(message: str) -> str:
            return json.dumps({"ok": False, "error": message}, ensure_ascii=False)

        def parse_day(value: str) -> Optional[date]:
            try:
                return date.fromisoformat(str(value).strip())
            except ValueError:
                return None

        def execute(name: str, args: dict) -> str:
            try:
                if name == "get_free_slots":
                    day = parse_day(args.get("date", ""))
                    if day is None:
                        return err("date must be YYYY-MM-DD")
                    slots = bk.free_slots(s, tenant, args.get("service_id", ""), day, now)
                    if not slots:
                        return ok(date=day.isoformat(), weekday=WEEKDAYS[day.weekday()],
                                  free_slots=[], note="No free times this day (closed or fully booked).")
                    return ok(date=day.isoformat(), weekday=WEEKDAYS[day.weekday()], free_slots=slots)

                if name == "create_booking":
                    day = parse_day(args.get("date", ""))
                    if day is None:
                        return err("date must be YYYY-MM-DD")
                    b = bk.create_booking(s, tenant, conv.wa_id, args.get("service_id", ""), day,
                                          str(args.get("time", "")).strip(),
                                          args.get("customer_name", ""), now, args.get("notes", "") or "")
                    service = tenant.service(b.service_id)
                    when = bk.format_local(tenant, b.start_at)
                    self.notify_staff(tenant, f"New booking {b.code}: {b.customer_name} (+{b.wa_id}) - "
                                              f"{service.name} - {when}" + (f" - note: {b.notes}" if b.notes else ""))
                    state["actions"].append(
                        f"✅ Booked: {service.name} for {b.customer_name}, {when}. Booking code {b.code}."
                        + (f" Price: {service.price}." if service.price else ""))
                    return ok(booking_code=b.code, service=service.name, when=when,
                              price=service.price, customer_name=b.customer_name)

                if name == "list_my_bookings":
                    items = [{"code": b.code, "service": (tenant.service(b.service_id).name
                                                          if tenant.service(b.service_id) else b.service_id),
                              "when": bk.format_local(tenant, b.start_at), "name": b.customer_name}
                             for b in bk.upcoming_bookings(s, tenant, conv.wa_id, now)]
                    return ok(bookings=items)

                if name == "cancel_booking":
                    b = bk.cancel_booking(s, tenant, conv.wa_id, args.get("code", ""))
                    self.notify_staff(tenant, f"Booking cancelled by customer: {b.code} {b.customer_name} "
                                              f"- {bk.format_local(tenant, b.start_at)}")
                    state["actions"].append(f"Your booking {b.code} has been cancelled.")
                    return ok(cancelled=b.code)

                if name == "alert_staff":
                    reason = str(args.get("reason", "")).strip() or "customer needs help"
                    state["alerted"] = True
                    state["actions"].append("I've passed your request to our team and they will contact you.")
                    call = " - wants a call/reply from a person" if args.get("callback_requested") else ""
                    self.notify_staff(tenant, f"FYI from the bot: +{conv.wa_id} ({conv.profile_name}){call}: "
                                              f"{reason}. The bot is still handling the chat. To reply yourself: "
                                              f"WhatsApp Business app, or /r {conv.wa_id} <message>")
                    return ok(staff_alerted=True,
                              instruction="Tell the customer the team has been informed and will contact them, "
                                          "then continue helping. You remain in charge of this chat.")

                return err(f"unknown tool {name}")
            except bk.BookingError as exc:
                return err(str(exc))
        return execute
