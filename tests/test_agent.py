import json
from datetime import timedelta

from sqlalchemy import select

from app.agent import (ERROR_REPLY, UNSUPPORTED_MEDIA_REPLY, Receptionist,
                       build_system_prompt)
from app.config import Settings
from app.db import Booking, Conversation
from app.llm import LLMError, ScriptedLLM
from tests.conftest import CUSTOMER, NOW, STAFF


def make(sessions, sender, clock, steps):
    llm = ScriptedLLM(steps)
    return Receptionist(Settings(), llm, sender, sessions, clock), llm


def test_full_booking_flow(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [
        {"text": "Hello! Which service would you like to book?"},
        {"tool": "get_free_slots", "args": {"service_id": "gp", "date": "2026-12-08"}},
        {"text": "We have 09:30, 10:00, 14:00. Which one?"},
        {"tool": "create_booking", "args": {"service_id": "gp", "date": "2026-12-08",
                                            "time": "14:00", "customer_name": "Ama Mensah"}},
        {"text": "Booked!"},
    ])
    agent.handle(tenant, CUSTOMER, "Ama", "text", "Hello, do you have a doctor today?")
    agent.handle(tenant, CUSTOMER, "Ama", "text", "General doctor today")
    agent.handle(tenant, CUSTOMER, "Ama", "text", "2pm, Ama Mensah, yes book it")

    slots_result = json.loads(llm.tool_results[0][2])
    assert slots_result["ok"] and "14:00" in slots_result["free_slots"]
    booking_result = json.loads(llm.tool_results[1][2])
    assert booking_result["ok"] and booking_result["booking_code"].startswith("SM-")

    with sessions() as s:
        b = s.scalar(select(Booking))
        assert b.customer_name == "Ama Mensah" and b.start_at == NOW.replace(hour=14)
    replies = [m["body"] for m in sender.to(CUSTOMER)]
    assert replies == ["Hello! Which service would you like to book?",
                       "We have 09:30, 10:00, 14:00. Which one?", "Booked!"]
    staff = sender.to(STAFF)
    assert staff and "New booking" in staff[0]["body"]
    # history given to the LLM alternates and includes earlier turns
    last_history = llm.calls[-1]["history"]
    assert [h["role"] for h in last_history] == ["user", "assistant", "user", "assistant", "user"]


def test_tool_errors_are_returned_to_llm_not_raised(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [
        {"tool": "create_booking", "args": {"service_id": "gp", "date": "2026-12-13",
                                            "time": "10:00", "customer_name": "Ama"}},
        {"tool": "get_free_slots", "args": {"service_id": "xray", "date": "2026-12-08"}},
        {"text": "Sorry, we're closed on Sunday."},
    ])
    agent.handle(tenant, CUSTOMER, "Ama", "text", "Book me Sunday 10am")
    assert json.loads(llm.tool_results[0][2])["ok"] is False
    assert "Unknown service" in json.loads(llm.tool_results[1][2])["error"]
    with sessions() as s:
        assert s.scalar(select(Booking)) is None


def test_emergency_skips_ai_and_alerts_staff(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [])
    agent.handle(tenant, CUSTOMER, "Ama", "text", "My father has CHEST PAIN and is sweating")
    assert llm.calls == []
    assert "112" in sender.to(CUSTOMER)[0]["body"]
    assert "URGENT" in sender.to(STAFF)[0]["body"]


def test_emergency_keyword_needs_word_boundary(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [{"text": "ok"}])
    agent.handle(tenant, CUSTOMER, "Ama", "text", "Is accidentally booking twice a problem?")
    assert len(llm.calls) == 1  # 'accident' inside 'accidentally' must not trigger


def test_voice_note_gets_fixed_reply(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [])
    agent.handle(tenant, CUSTOMER, "Ama", "audio", "")
    assert sender.to(CUSTOMER)[0]["body"] == UNSUPPORTED_MEDIA_REPLY
    assert llm.calls == []


def test_alert_staff_keeps_bot_in_the_chat(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [
        {"tool": "alert_staff", "args": {"reason": "asks if Acacia insurance is accepted",
                                         "callback_requested": True}},
        {"text": "I've asked our team, they will contact you. Can I book you an appointment meanwhile?"},
        {"text": "Sure, which day suits you?"},
    ])
    agent.handle(tenant, CUSTOMER, "Ama", "text", "Do you accept Acacia insurance?")
    alert = sender.to(STAFF)[0]["body"]
    assert "FYI" in alert and "still handling" in alert and "wants a call" in alert
    agent.handle(tenant, CUSTOMER, "Ama", "text", "ok yes book me")
    assert sender.to(CUSTOMER)[-1]["body"] == "Sure, which day suits you?"  # bot answered, no waiting
    with sessions() as s:
        assert s.scalar(select(Conversation).where(Conversation.wa_id == CUSTOMER)).human_until is None


def test_bot_pauses_only_while_staff_type_then_resumes(sessions, tenant, sender, clock):
    agent, llm = make(sessions, sender, clock, [{"text": "Back to bot"}])
    agent.handle_echo(tenant, CUSTOMER, "Hi, Abena from reception here")
    agent.handle(tenant, CUSTOMER, "Ama", "text", "Thanks Abena")
    assert llm.calls == []                         # staff is talking -> bot quiet
    clock.now = NOW + timedelta(minutes=31)
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hello?")
    assert sender.to(CUSTOMER)[-1]["body"] == "Back to bot"   # resumed by itself


def test_takeover_zero_means_bot_never_pauses(sessions, tenant, sender, clock):
    agent = Receptionist(Settings(staff_takeover_minutes=0), ScriptedLLM([{"text": "bot here"}]),
                         sender, sessions, clock)
    agent.handle_echo(tenant, CUSTOMER, "staff message")
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hi")
    assert sender.to(CUSTOMER)[-1]["body"] == "bot here"


def test_llm_hiccup_is_retried(sessions, tenant, sender, clock):
    class Flaky:
        calls = 0
        def run(self, *a, **k):
            Flaky.calls += 1
            if Flaky.calls == 1:
                raise LLMError("timeout")
            return "Hello!"
    agent = Receptionist(Settings(), Flaky(), sender, sessions, clock, sleep=lambda s: None)
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hello")
    assert sender.to(CUSTOMER)[-1]["body"] == "Hello!" and sender.to(STAFF) == []


def test_llm_failure_sends_apology_and_alerts_staff(sessions, tenant, sender, clock):
    class Broken:
        def run(self, *a, **k):
            raise LLMError("down")
    agent = Receptionist(Settings(), Broken(), sender, sessions, clock, sleep=lambda s: None)
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hello")
    assert sender.to(CUSTOMER)[0]["body"] == ERROR_REPLY
    assert "Bot error" in sender.to(STAFF)[0]["body"]
    with sessions() as s:  # bot does not switch itself off after an error
        assert s.scalar(select(Conversation).where(Conversation.wa_id == CUSTOMER)).human_until is None


def test_staff_commands(sessions, tenant, sender, clock):
    agent, _ = make(sessions, sender, clock, [{"text": "hi"}])
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hello")           # opens the 24h window
    agent.handle(tenant, STAFF, "Nurse", "text", f"/r +{CUSTOMER} Hi Ama, this is Nurse Abena.")
    assert sender.to(CUSTOMER)[-1]["body"] == "Hi Ama, this is Nurse Abena."
    with sessions() as s:
        conv = s.scalar(select(Conversation).where(Conversation.wa_id == CUSTOMER))
        assert conv.human_until is not None
    agent.handle(tenant, STAFF, "Nurse", "text", f"/bot {CUSTOMER}")
    with sessions() as s:
        assert s.scalar(select(Conversation).where(Conversation.wa_id == CUSTOMER)).human_until is None
    agent.handle(tenant, STAFF, "Nurse", "text", "/today")
    assert "No bookings today" in sender.to(STAFF)[-1]["body"]
    agent.handle(tenant, STAFF, "Nurse", "text", "/r 233000000000 hello")
    assert "24h" in sender.to(STAFF)[-1]["body"]


def test_system_prompt_contains_calendar_and_clinic_rules(tenant):
    prompt = build_system_prompt(tenant, NOW)
    assert "2026-12-08 Tuesday today: 08:00-20:00" in prompt
    assert "2026-12-13 Sunday: CLOSED" in prompt
    assert "MEDICAL SAFETY" in prompt
    assert "id `lab`" in prompt and "walk-in only" in prompt


class Overloaded:
    def __init__(self, fail_times):
        self.fail_times, self.calls = fail_times, 0

    def run(self, *a, **k):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise LLMError("503 model is currently experiencing high demand")
        return "Hello from main"


def test_overloaded_model_is_retried_with_backoff(sessions, tenant, sender, clock):
    waits = []
    main = Overloaded(fail_times=2)
    agent = Receptionist(Settings(), main, sender, sessions, clock, sleep=waits.append)
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hi")
    assert sender.to(CUSTOMER)[-1]["body"] == "Hello from main"
    assert main.calls == 3 and waits == [1.5, 4.0] and sender.to(STAFF) == []


def test_fallback_model_used_when_main_keeps_failing(sessions, tenant, sender, clock):
    main = Overloaded(fail_times=99)
    agent = Receptionist(Settings(), main, sender, sessions, clock,
                         fallback_llm=ScriptedLLM([{"text": "Hello from fallback"}]),
                         sleep=lambda s: None)
    agent.handle(tenant, CUSTOMER, "Ama", "text", "hi")
    assert main.calls == 3
    assert sender.to(CUSTOMER)[-1]["body"] == "Hello from fallback"


def test_no_retry_after_booking_and_fixed_confirmation(sessions, tenant, sender, clock):
    class BooksThenFails:
        calls = 0
        def run(self, system, history, tools, execute, max_steps=6):
            BooksThenFails.calls += 1
            execute("create_booking", {"service_id": "gp", "date": "2026-12-08", "time": "14:00",
                                       "customer_name": "Ama Mensah"})
            raise LLMError("503 while writing the final reply")
    agent = Receptionist(Settings(), BooksThenFails(), sender, sessions, clock,
                         fallback_llm=ScriptedLLM([{"text": "never used"}]), sleep=lambda s: None)
    agent.handle(tenant, CUSTOMER, "Ama", "text", "yes book 2pm")
    with sessions() as s:
        assert s.query(Booking).count() == 1           # booked exactly once
    assert BooksThenFails.calls == 1
    reply = sender.to(CUSTOMER)[-1]["body"]
    assert reply.startswith("✅ Booked: General Doctor (OPD) for Ama Mensah") and "SM-" in reply
    assert not any("Bot error" in m["body"] for m in sender.to(STAFF))
