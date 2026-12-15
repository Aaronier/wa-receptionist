"""Public privacy policy page (/privacy), required by Meta to publish the app.

Built from the running configuration so it always names the businesses served and the
AI provider actually in use. Keep the promises here in line with what the code does
(e.g. RETENTION_DAYS is enforced by reminders.purge_old_data).
"""
from __future__ import annotations

from datetime import date
from html import escape

from .config import Settings
from .tenants import TenantRegistry


def _ai_provider(settings: Settings) -> str:
    base = settings.llm_base_url.lower()
    if settings.llm_provider == "anthropic" or "anthropic" in base:
        return "Anthropic PBC (Claude)"
    if "googleapis" in base or "gemini" in settings.llm_model.lower():
        return "Google LLC (Gemini)"
    if "groq" in base:
        return "Groq Inc."
    if settings.llm_provider == "openai" and not base:
        return "OpenAI"
    return "an AI language model provider"


def render_privacy_page(settings: Settings, registry: TenantRegistry) -> str:
    op = escape(settings.operator_name or "the service operator")
    email = escape(settings.operator_email)
    contact = f'<a href="mailto:{email}">{email}</a>' if email else "the contact details of the business you messaged"
    address = f"<br>{escape(settings.operator_address)}" if settings.operator_address else ""
    businesses = "".join(f"<li>{escape(t.name)}</li>" for t in registry.all()) or "<li>-</li>"
    ai = escape(_ai_provider(settings))
    days = settings.retention_days

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Privacy Policy - WhatsApp Assistant</title>
<style>
 body{{font:16px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1f2933;max-width:760px;margin:0 auto;padding:32px 20px 64px}}
 h1{{font-size:28px;margin:0 0 4px}} h2{{font-size:19px;margin:32px 0 8px}}
 .muted{{color:#616e7c;font-size:14px}} ul{{padding-left:22px}} a{{color:#0b6bcb}}
</style></head><body>
<h1>Privacy Policy</h1>
<p class="muted">WhatsApp booking and information assistant · last updated {date.today():%d %B %Y}</p>

<p>This page explains how personal data is handled when you message one of the businesses below
on WhatsApp and their automated assistant replies to you.</p>

<h2>Who is responsible</h2>
<p>The business you message decides how your data is used for its services (data controller).
The assistant is operated on its behalf by {op}{address} (data processor).
Contact for privacy questions: {contact}.</p>
<p>Businesses currently using this assistant:</p><ul>{businesses}</ul>

<h2>What data we process</h2>
<ul>
 <li>Your WhatsApp phone number and WhatsApp profile name</li>
 <li>The messages you send and the replies you receive</li>
 <li>Booking details you give us: name, service, date and time, and any note you add</li>
</ul>
<p>Please do not send detailed medical information, ID numbers or payment details in the chat.
The assistant does not need them and does not give medical advice.</p>

<h2>Why we use it</h2>
<ul>
 <li>To answer your questions about the business (opening hours, prices, location, services)</li>
 <li>To make, change, cancel and remind you of bookings</li>
 <li>To pass your request to the business's staff when a person needs to help you</li>
 <li>For urgent messages: to alert staff immediately</li>
</ul>
<p>We process this data because you contacted the business and asked for this service.
We do not sell your data or use it for advertising.</p>

<h2>Who receives the data</h2>
<ul>
 <li><b>The business you messaged</b> and its staff (bookings, alerts, conversations)</li>
 <li><b>Meta Platforms (WhatsApp)</b>, which transmits the messages</li>
 <li><b>{ai}</b>, which generates the assistant's replies from your message and the conversation history</li>
 <li><b>Hetzner Online GmbH</b>, which hosts the server in the European Union</li>
</ul>
<p>Data is therefore processed outside Ghana (in the EU and, by the providers above, possibly in other countries).</p>

<h2>How long we keep it</h2>
<p>Chat messages and past bookings are deleted automatically after {days} days.
Daily backups are kept for up to 5 weeks and then overwritten.</p>

<h2>Your rights</h2>
<p>You can ask to see, correct or delete your data, or object to its use, by contacting {contact}
or the business you messaged. If you stop messaging, the assistant will not contact you except
for reminders about bookings you made. You also have the right to complain to the Data Protection
Commission of Ghana (<a href="https://dataprotection.org.gh">dataprotection.org.gh</a>).</p>

<h2 id="deletion">Data deletion request</h2>
<p>To have your data deleted, send a message to {contact} with the phone number you used on
WhatsApp. We will delete your conversations and bookings within 30 days and confirm by reply.</p>
</body></html>"""
