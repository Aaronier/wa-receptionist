"""HTTP entry point: Meta webhook, health check and a small admin API."""
from __future__ import annotations

import csv
import io
import json
import logging
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Optional

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from . import bookings as bk
from .agent import Receptionist
from .config import Settings, load_settings
from .db import Booking, ProcessedMessage, make_session_factory, utcnow
from .llm import LLM, make_llm
from .privacy import render_privacy_page
from .reminders import ReminderThread
from .tenants import TenantRegistry
from .whatsapp import (Sender, WhatsAppSender, describe_errors, parse_statuses, parse_webhook,
                       verify_signature)

log = logging.getLogger("receptionist")


def create_app(settings: Optional[Settings] = None, *, llm: Optional[LLM] = None,
               sender: Optional[Sender] = None, registry: Optional[TenantRegistry] = None,
               clock=utcnow) -> FastAPI:
    settings = settings or load_settings()
    registry = registry or TenantRegistry.from_dir(settings.tenants_dir)
    sessions = make_session_factory(settings.database_url)
    sender = sender or WhatsAppSender(settings.graph_version)
    llm = llm or make_llm(settings.llm_provider, settings.llm_api_key, settings.llm_model,
                          settings.llm_max_tokens, settings.llm_base_url)
    fallback = None
    if settings.llm_fallback_model and settings.llm_fallback_model != settings.llm_model:
        fallback = make_llm(settings.llm_provider, settings.llm_api_key, settings.llm_fallback_model,
                            settings.llm_max_tokens, settings.llm_base_url)
    agent = Receptionist(settings, llm, sender, sessions, clock, fallback_llm=fallback)

    if not settings.app_secret and not settings.allow_unsigned_webhooks:
        log.warning("WA_APP_SECRET is not set - all webhook POSTs will be rejected.")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        thread = None
        if settings.scheduler_enabled:
            thread = ReminderThread(registry, sender, sessions, settings.scheduler_interval_seconds, clock,
                                    settings.retention_days)
            thread.start()
        log.info("Loaded tenants: %s", ", ".join(t.id for t in registry.all()) or "(none)")
        yield
        if thread:
            thread.stop()

    app = FastAPI(title="WhatsApp AI Receptionist", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.agent, app.state.sessions, app.state.registry = agent, sessions, registry

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy():
        return HTMLResponse(render_privacy_page(settings, registry))

    @app.get("/health")
    def health():
        return {"ok": True, "tenants": len(registry.all())}

    # ---- Meta webhook ----------------------------------------------------------------
    @app.get("/webhook")
    def verify(mode: str = Query("", alias="hub.mode"),
               token: str = Query("", alias="hub.verify_token"),
               challenge: str = Query("", alias="hub.challenge")):
        if mode == "subscribe" and settings.verify_token and token == settings.verify_token:
            return PlainTextResponse(challenge)
        raise HTTPException(status_code=403, detail="verification failed")

    @app.post("/webhook")
    async def receive(request: Request, background: BackgroundTasks,
                      x_hub_signature_256: Optional[str] = Header(default=None)):
        raw = await request.body()
        if settings.app_secret:
            if not verify_signature(settings.app_secret, raw, x_hub_signature_256):
                raise HTTPException(status_code=403, detail="bad signature")
        elif not settings.allow_unsigned_webhooks:
            raise HTTPException(status_code=403, detail="webhook secret not configured")
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="invalid json")

        # Delivery reports: failures are logged with Meta's reason (error code + text).
        for st in parse_statuses(payload):
            if st.status == "failed":
                log.warning("Delivery FAILED to +%s (%s): %s", st.recipient, st.message_id,
                            describe_errors(st.errors))
            else:
                log.info("Delivery %s to +%s", st.status, st.recipient)

        for msg in parse_webhook(payload):
            tenant = registry.for_phone_number_id(msg.phone_number_id)
            if tenant is None:
                log.warning("Message for unknown phone_number_id %s", msg.phone_number_id)
                continue
            # Meta retries webhooks; handle every message id only once.
            with sessions() as s:
                try:
                    s.add(ProcessedMessage(wa_message_id=msg.message_id or f"noid-{utcnow().timestamp()}"))
                    s.commit()
                except IntegrityError:
                    s.rollback()
                    continue
            if msg.kind == "echo":
                background.add_task(agent.handle_echo, tenant, msg.wa_id, msg.text)
            else:
                background.add_task(agent.handle, tenant, msg.wa_id, msg.profile_name,
                                    msg.msg_type, msg.text)
        return {"ok": True}  # answer Meta fast; the reply is sent in the background

    # ---- admin -----------------------------------------------------------------------
    def require_admin(key: Optional[str]) -> None:
        if not settings.admin_key or key != settings.admin_key:
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/admin/{tenant_id}/bookings.csv")
    def bookings_csv(tenant_id: str, x_admin_key: Optional[str] = Header(default=None),
                     key: Optional[str] = Query(default=None),
                     days: int = Query(default=30, ge=1, le=366)):
        require_admin(x_admin_key or key)
        tenant = registry.get(tenant_id)
        if tenant is None:
            raise HTTPException(status_code=404, detail="unknown tenant")
        since = utcnow() - timedelta(days=days)
        with sessions() as s:
            rows = list(s.scalars(select(Booking).where(Booking.tenant_id == tenant.id,
                                                        Booking.start_at >= since)
                                  .order_by(Booking.start_at)))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["code", "start_local", "service", "customer_name", "phone", "status",
                    "reminder", "notes", "created_utc"])
        for b in rows:
            svc = tenant.service(b.service_id)
            w.writerow([b.code, bk.format_local(tenant, b.start_at), svc.name if svc else b.service_id,
                        b.customer_name, "+" + b.wa_id, b.status, b.reminder_status, b.notes,
                        b.created_at.isoformat(timespec="minutes")])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{tenant.id}-bookings.csv"'})

    @app.get("/admin/{tenant_id}/stats")
    def stats(tenant_id: str, x_admin_key: Optional[str] = Header(default=None),
              key: Optional[str] = Query(default=None),
              days: int = Query(default=30, ge=1, le=366)):
        """Numbers for the monthly client report."""
        require_admin(x_admin_key or key)
        tenant = registry.get(tenant_id)
        if tenant is None:
            raise HTTPException(status_code=404, detail="unknown tenant")
        from .db import Conversation, Message
        since = utcnow() - timedelta(days=days)
        with sessions() as s:
            convs = list(s.scalars(select(Conversation).where(Conversation.tenant_id == tenant.id)))
            conv_ids = [c.id for c in convs]
            active = {m.conversation_id for m in s.scalars(
                select(Message).where(Message.conversation_id.in_(conv_ids or [-1]),
                                      Message.role == "user", Message.created_at >= since))}
            inbound = s.query(Message).filter(Message.conversation_id.in_(conv_ids or [-1]),
                                              Message.role == "user",
                                              Message.created_at >= since).count()
            outbound = s.query(Message).filter(Message.conversation_id.in_(conv_ids or [-1]),
                                               Message.role == "assistant",
                                               Message.created_at >= since).count()
            bookings = list(s.scalars(select(Booking).where(Booking.tenant_id == tenant.id,
                                                            Booking.created_at >= since)))
        return {
            "tenant": tenant.id, "period_days": days,
            "customers_who_wrote": len(active),
            "messages_in": inbound, "messages_out": outbound,
            "bookings_made": len(bookings),
            "bookings_cancelled": sum(b.status == "cancelled" for b in bookings),
            "reminders_sent": sum(b.reminder_status == "sent" for b in bookings),
        }

    return app


def build() -> FastAPI:  # used by uvicorn --factory
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app()
