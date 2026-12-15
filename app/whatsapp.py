"""WhatsApp Cloud API: webhook parsing, signature check and message sending."""
from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import Optional, Protocol

import httpx

from .tenants import Tenant

log = logging.getLogger(__name__)


@dataclass
class Incoming:
    phone_number_id: str
    wa_id: str            # customer's number (sender for "message", recipient for "echo")
    message_id: str
    msg_type: str
    text: str             # empty for media we don't read
    profile_name: str = ""
    kind: str = "message"  # "message" = customer wrote to us
                           # "echo"    = staff wrote from the WhatsApp Business app (coexistence)


def verify_signature(app_secret: str, raw_body: bytes, header: Optional[str]) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def _text_of(m: dict) -> str:
    mtype = m.get("type", "")
    if mtype == "text":
        return (m.get("text") or {}).get("body", "")
    if mtype == "interactive":
        inter = m.get("interactive") or {}
        reply = inter.get("button_reply") or inter.get("list_reply") or {}
        return reply.get("title", "")
    if mtype == "button":  # quick-reply button on a template
        return (m.get("button") or {}).get("text", "")
    return ""


def parse_webhook(payload: dict) -> list[Incoming]:
    """Extract customer messages (and staff app echoes) from a webhook payload.
    Delivery statuses and other events are ignored."""
    out: list[Incoming] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            phone_number_id = (value.get("metadata") or {}).get("phone_number_id", "")
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name", "")
                     for c in value.get("contacts", []) or []}
            for m in value.get("messages", []) or []:
                out.append(Incoming(
                    phone_number_id=phone_number_id, wa_id=m.get("from", ""),
                    message_id=m.get("id", ""), msg_type=m.get("type", ""),
                    text=_text_of(m).strip(), profile_name=names.get(m.get("from"), ""),
                ))
            # Coexistence: messages staff typed in the WhatsApp Business app
            for m in value.get("message_echoes", []) or []:
                out.append(Incoming(
                    phone_number_id=phone_number_id, wa_id=m.get("to", ""),
                    message_id=m.get("id", ""), msg_type=m.get("type", ""),
                    text=_text_of(m).strip(), kind="echo",
                ))
    return out


@dataclass
class StatusEvent:
    """Delivery report for a message we sent (sent / delivered / read / failed)."""
    phone_number_id: str
    message_id: str
    recipient: str
    status: str
    errors: list[dict]


def parse_statuses(payload: dict) -> list[StatusEvent]:
    out: list[StatusEvent] = []
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value") or {}
            pnid = (value.get("metadata") or {}).get("phone_number_id", "")
            for st in value.get("statuses", []) or []:
                out.append(StatusEvent(
                    phone_number_id=pnid, message_id=st.get("id", ""),
                    recipient=st.get("recipient_id", ""), status=st.get("status", ""),
                    errors=st.get("errors") or [],
                ))
    return out


def describe_errors(errors: list[dict]) -> str:
    parts = []
    for e in errors:
        details = (e.get("error_data") or {}).get("details", "")
        parts.append(f"{e.get('code')} {e.get('title') or e.get('message', '')}"
                     + (f" - {details}" if details else ""))
    return "; ".join(parts) or "no error details"


class Sender(Protocol):
    def send_text(self, tenant: Tenant, to: str, body: str) -> bool: ...
    def send_template(self, tenant: Tenant, to: str, name: str, language: str,
                      params: list[str]) -> bool: ...


def clean_template_param(value: str) -> str:
    # Meta rejects template variables containing newlines, tabs or 4+ consecutive spaces.
    value = " | ".join(line.strip() for line in value.splitlines() if line.strip())
    return value.replace("\t", " ")[:1000]


class WhatsAppSender:
    def __init__(self, graph_version: str, client: Optional[httpx.Client] = None):
        self.base = f"https://graph.facebook.com/{graph_version}"
        self.client = client or httpx.Client(timeout=20)

    def _post(self, tenant: Tenant, payload: dict) -> bool:
        url = f"{self.base}/{tenant.whatsapp.phone_number_id}/messages"
        try:
            r = self.client.post(url, json=payload,
                                 headers={"Authorization": f"Bearer {tenant.whatsapp.token}"})
        except httpx.HTTPError as exc:
            log.error("WhatsApp send failed for %s: %s", tenant.id, exc)
            return False
        if r.status_code >= 400:
            log.error("WhatsApp API error %s for %s: %s", r.status_code, tenant.id, r.text[:500])
            return False
        return True

    def send_text(self, tenant: Tenant, to: str, body: str) -> bool:
        return self._post(tenant, {
            "messaging_product": "whatsapp", "recipient_type": "individual", "to": to,
            "type": "text", "text": {"preview_url": False, "body": body[:4096]},
        })

    def send_template(self, tenant: Tenant, to: str, name: str, language: str,
                      params: list[str]) -> bool:
        template: dict = {"name": name, "language": {"code": language}}
        if params:
            template["components"] = [{
                "type": "body",
                "parameters": [{"type": "text", "text": clean_template_param(p)} for p in params],
            }]
        return self._post(tenant, {"messaging_product": "whatsapp", "to": to,
                                   "type": "template", "template": template})


class ConsoleSender:
    """Prints messages instead of sending them. Used by scripts/chat.py."""

    def send_text(self, tenant: Tenant, to: str, body: str) -> bool:
        tag = "STAFF" if to in tenant.staff_numbers else "BOT"
        print(f"\n[{tag} -> {to}]\n{body}\n")
        return True

    def send_template(self, tenant: Tenant, to: str, name: str, language: str,
                      params: list[str]) -> bool:
        print(f"\n[TEMPLATE {name} -> {to}] {params}\n")
        return True


class RecordingSender:
    """Keeps sent messages in a list. Used by tests."""

    def __init__(self):
        self.sent: list[dict] = []

    def send_text(self, tenant: Tenant, to: str, body: str) -> bool:
        self.sent.append({"kind": "text", "tenant": tenant.id, "to": to, "body": body})
        return True

    def send_template(self, tenant: Tenant, to: str, name: str, language: str,
                      params: list[str]) -> bool:
        self.sent.append({"kind": "template", "tenant": tenant.id, "to": to,
                          "name": name, "params": params})
        return True

    def to(self, number: str) -> list[dict]:
        return [m for m in self.sent if m["to"] == number]
