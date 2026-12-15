import hashlib
import hmac
import json
from datetime import date, timedelta

import httpx
from fastapi.testclient import TestClient

from app import bookings as bk
from app.db import Conversation
from app.llm import AnthropicLLM, OpenAICompatibleLLM, ScriptedLLM, ToolSpec
from app.main import create_app
from app.reminders import send_due_reminders
from app.tenants import TemplateRef
from app.whatsapp import WhatsAppSender, clean_template_param
from tests.conftest import APP_SECRET, CUSTOMER, NOW


def payload(text="Hello", msg_id="wamid.1", pnid="PNID123"):
    return {"object": "whatsapp_business_account", "entry": [{"id": "WABA", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "233300000000", "phone_number_id": pnid},
            "contacts": [{"profile": {"name": "Ama"}, "wa_id": CUSTOMER}],
            "messages": [{"from": CUSTOMER, "id": msg_id, "timestamp": "1765184400",
                          "type": "text", "text": {"body": text}}]}}]}]}


def signed(body: dict):
    raw = json.dumps(body).encode()
    sig = "sha256=" + hmac.new(APP_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Hub-Signature-256": sig, "Content-Type": "application/json"}


def client(settings, registry, sender, clock, steps):
    llm = ScriptedLLM(steps)
    app = create_app(settings, llm=llm, sender=sender, registry=registry, clock=clock)
    return TestClient(app), llm


def test_verify_handshake(settings, registry, sender, clock):
    c, _ = client(settings, registry, sender, clock, [])
    ok = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    bad = c.get("/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "42"})
    assert bad.status_code == 403


def test_signed_message_is_answered_once(settings, registry, sender, clock):
    c, llm = client(settings, registry, sender, clock, [{"text": "Hi Ama!"}, {"text": "second"}])
    raw, headers = signed(payload())
    assert c.post("/webhook", content=raw, headers=headers).status_code == 200
    assert c.post("/webhook", content=raw, headers=headers).status_code == 200  # Meta retry
    assert [m["body"] for m in sender.to(CUSTOMER)] == ["Hi Ama!"]


def test_bad_signature_rejected(settings, registry, sender, clock):
    c, llm = client(settings, registry, sender, clock, [])
    raw, _ = signed(payload())
    r = c.post("/webhook", content=raw, headers={"X-Hub-Signature-256": "sha256=deadbeef"})
    assert r.status_code == 403 and sender.sent == []


def test_unknown_number_and_status_events_ignored(settings, registry, sender, clock):
    c, llm = client(settings, registry, sender, clock, [])
    raw, headers = signed(payload(pnid="OTHER"))
    assert c.post("/webhook", content=raw, headers=headers).status_code == 200
    status_only = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "PNID123"},
                                                       "statuses": [{"id": "x", "status": "read"}]}}]}]}
    raw, headers = signed(status_only)
    assert c.post("/webhook", content=raw, headers=headers).status_code == 200
    assert sender.sent == []


def test_echo_event_parsed(settings, registry, sender, clock):
    c, llm = client(settings, registry, sender, clock, [])
    echo = {"entry": [{"changes": [{"field": "smb_message_echoes", "value": {
        "metadata": {"phone_number_id": "PNID123"},
        "message_echoes": [{"from": "233300000000", "to": CUSTOMER, "id": "wamid.e1",
                            "type": "text", "text": {"body": "Hi from reception"}}]}}]}]}
    raw, headers = signed(echo)
    c.post("/webhook", content=raw, headers=headers)
    with c.app.state.sessions() as s:
        conv = s.query(Conversation).filter_by(wa_id=CUSTOMER).one()
        assert conv.human_until is not None


def test_admin_csv_and_stats(settings, registry, sender, clock, tenant):
    c, _ = client(settings, registry, sender, clock, [])
    with c.app.state.sessions() as s:
        bk.create_booking(s, tenant, CUSTOMER, "gp", date(2026, 12, 8), "14:00", "Ama Mensah", NOW)
    assert c.get("/admin/st-marys/bookings.csv").status_code == 401
    r = c.get("/admin/st-marys/bookings.csv", headers={"X-Admin-Key": "adm"})
    assert r.status_code == 200 and "Ama Mensah" in r.text and "+" + CUSTOMER in r.text
    stats = c.get("/admin/st-marys/stats", params={"key": "adm", "days": 30}).json()
    assert stats["bookings_made"] == 1


def test_reminders(sessions, registry, tenant, sender):
    with sessions() as s:
        b1 = bk.create_booking(s, tenant, CUSTOMER, "gp", date(2026, 12, 8), "09:30", "Ama", NOW)
        b2 = bk.create_booking(s, tenant, "233247777777", "gp", date(2026, 12, 8), "10:00", "Kofi", NOW)
        b3 = bk.create_booking(s, tenant, "233246666666", "gp", date(2026, 12, 8), "15:00", "Yaw", NOW)
        s.add(Conversation(tenant_id=tenant.id, wa_id=CUSTOMER, last_inbound_at=NOW - timedelta(hours=1)))
        s.commit()
    send_due_reminders(registry, sender, sessions, NOW)
    with sessions() as s:
        from app.db import Booking
        status = {b.customer_name: b.reminder_status for b in s.query(Booking)}
    assert status == {"Ama": "sent", "Kofi": "skipped", "Yaw": "pending"}  # Kofi: no window, no template
    assert "Reminder" in sender.to(CUSTOMER)[0]["body"]

    # with a template configured, people outside the 24h window get the template
    tenant.reminder_template = TemplateRef(name="appointment_reminder")
    send_due_reminders(registry, sender, sessions, NOW + timedelta(hours=5, minutes=30))
    tmpl = sender.to("233246666666")[0]
    assert tmpl["kind"] == "template" and tmpl["params"][0] == "Yaw"


def test_template_param_cleaning():
    assert clean_template_param("line1\nline2\tx") == "line1 | line2 x"


def test_whatsapp_sender_payload(tenant, monkeypatch):
    monkeypatch.setenv("WA_TOKEN_ST_MARYS", "tok")
    seen = {}

    def handler(request: httpx.Request):
        seen["url"], seen["auth"] = str(request.url), request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"messages": [{"id": "x"}]})

    s = WhatsAppSender("v23.0", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert s.send_text(tenant, CUSTOMER, "hi")
    assert seen["url"] == "https://graph.facebook.com/v23.0/PNID123/messages"
    assert seen["auth"] == "Bearer tok" and seen["body"]["text"]["body"] == "hi"


TOOLS = [ToolSpec("echo", "echo", {"type": "object", "properties": {"x": {"type": "string"}}})]


def test_anthropic_tool_loop():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(200, json={"stop_reason": "tool_use", "content": [
                {"type": "text", "text": "checking"},
                {"type": "tool_use", "id": "tu1", "name": "echo", "input": {"x": "a"}}]})
        assert body["messages"][-1]["content"][0] == {"type": "tool_result", "tool_use_id": "tu1",
                                                      "content": "got a"}
        return httpx.Response(200, json={"stop_reason": "end_turn",
                                         "content": [{"type": "text", "text": "done"}]})

    llm = AnthropicLLM("k", "m", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = llm.run("sys", [{"role": "user", "content": "hi"}], TOOLS, lambda n, a: f"got {a['x']}")
    assert out == "done" and calls[0]["system"] == "sys" and calls[0]["tools"][0]["name"] == "echo"


def test_openai_tool_loop():
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "c1", "type": "function",
                                "function": {"name": "echo", "arguments": "{\"x\": \"b\"}"}}]}}]})
        assert body["messages"][-1] == {"role": "tool", "tool_call_id": "c1", "content": "got b"}
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    llm = OpenAICompatibleLLM("k", "m", client=httpx.Client(transport=httpx.MockTransport(handler)))
    out = llm.run("sys", [{"role": "user", "content": "hi"}], TOOLS, lambda n, a: f"got {a['x']}")
    assert out == "ok" and calls[0]["messages"][0] == {"role": "system", "content": "sys"}


def test_failed_delivery_is_logged_with_reason(settings, registry, sender, clock, caplog):
    c, _ = client(settings, registry, sender, clock, [])
    body = {"entry": [{"changes": [{"value": {"metadata": {"phone_number_id": "PNID123"}, "statuses": [
        {"id": "wamid.X", "status": "failed", "recipient_id": "491786106303",
         "errors": [{"code": 131026, "title": "Message undeliverable",
                     "error_data": {"details": "Receiver is incapable of receiving this message"}}]},
        {"id": "wamid.Y", "status": "delivered", "recipient_id": CUSTOMER}]}}]}]}
    raw, headers = signed(body)
    with caplog.at_level("INFO", logger="receptionist"):
        assert c.post("/webhook", content=raw, headers=headers).status_code == 200
    text = caplog.text
    assert "Delivery FAILED to +491786106303" in text and "131026 Message undeliverable" in text
    assert "Delivery delivered to +" + CUSTOMER in text
    assert sender.sent == []


def test_privacy_page_lists_businesses_and_provider(settings, registry, sender, clock):
    settings.operator_email = "privacy@example.com"
    settings.llm_provider, settings.llm_base_url = "openai", "https://generativelanguage.googleapis.com/v1beta/openai"
    c, _ = client(settings, registry, sender, clock, [])
    r = c.get("/privacy")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "St. Mary&#x27;s Clinic" in r.text and "Google LLC (Gemini)" in r.text
    assert "mailto:privacy@example.com" in r.text and 'id="deletion"' in r.text
    assert "after 365 days" in r.text


def test_retention_purge(sessions, tenant):
    from app.db import Message, ProcessedMessage
    from app.reminders import purge_old_data
    old, recent = NOW - timedelta(days=400), NOW - timedelta(days=10)
    with sessions() as s:
        c_old = Conversation(tenant_id=tenant.id, wa_id="233200000001", last_inbound_at=old)
        c_new = Conversation(tenant_id=tenant.id, wa_id="233200000002", last_inbound_at=recent)
        s.add_all([c_old, c_new]); s.flush()
        s.add_all([Message(conversation_id=c_old.id, role="user", text="old", created_at=old),
                   Message(conversation_id=c_new.id, role="user", text="old", created_at=old),
                   Message(conversation_id=c_new.id, role="user", text="new", created_at=recent),
                   ProcessedMessage(wa_message_id="x", created_at=old)])
        from app.db import Booking
        s.add_all([Booking(tenant_id=tenant.id, code="SM-OLD1", wa_id="1", customer_name="A",
                           service_id="gp", start_at=old),
                   Booking(tenant_id=tenant.id, code="SM-NEW1", wa_id="1", customer_name="B",
                           service_id="gp", start_at=NOW + timedelta(days=1))])
        s.commit()
    result = purge_old_data(sessions, NOW, 365)
    assert result == {"messages": 2, "bookings": 1, "conversations": 1}
    with sessions() as s:
        from app.db import Booking
        assert [m.text for m in s.query(Message)] == ["new"]
        assert [b.code for b in s.query(Booking)] == ["SM-NEW1"]
        assert [c.wa_id for c in s.query(Conversation)] == ["233200000002"]
        assert s.query(ProcessedMessage).count() == 0
