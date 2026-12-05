"""Tenant (= one business) configuration, loaded from tenants/*.yaml.

One YAML file per business. Secrets (WhatsApp access tokens) are NOT stored in the
YAML: the file only names the environment variable that holds the token.
"""
from __future__ import annotations

import os
import re
from datetime import date, time
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field, field_validator

WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class TemplateRef(BaseModel):
    """A pre-approved WhatsApp message template (needed to message people outside the 24h window)."""
    name: str
    language: str = "en"


class WhatsAppConfig(BaseModel):
    phone_number_id: str
    token_env: str  # name of the env var holding this number's access token

    @property
    def token(self) -> str:
        return os.environ.get(self.token_env, "")


class Service(BaseModel):
    id: str
    name: str
    price: str = ""
    description: str = ""
    bookable: bool = True
    duration_min: int = 30
    capacity: int = 1  # bookings allowed in the same slot (e.g. 2 doctors)


class Emergency(BaseModel):
    enabled: bool = False
    keywords: list[str] = Field(default_factory=list)
    message: str = ""


class Tenant(BaseModel):
    id: str
    name: str
    business_type: str = "general"   # clinic | restaurant | hotel | general
    timezone: str = "Africa/Accra"
    booking_prefix: str = "BK"
    whatsapp: WhatsAppConfig
    staff_numbers: list[str] = Field(default_factory=list)  # international format, no '+', e.g. 233241234567
    staff_alert_template: Optional[TemplateRef] = None      # template with ONE body variable {{1}}
    reminder_template: Optional[TemplateRef] = None         # template with body vars {{1}} name, {{2}} service, {{3}} time
    reminder_minutes_before: int = 60
    address: str = ""
    maps_link: str = ""
    phone: str = ""
    opening_hours: dict[str, Optional[list[str]]] = Field(default_factory=dict)  # mon: ["08:00","20:00"] or null
    closed_dates: list[date] = Field(default_factory=list)
    booking_horizon_days: int = 7
    min_lead_minutes: int = 30
    services: list[Service] = Field(default_factory=list)
    faq: str = ""
    extra_instructions: str = ""
    emergency: Emergency = Field(default_factory=Emergency)

    @field_validator("opening_hours")
    @classmethod
    def _check_hours(cls, v: dict) -> dict:
        for day, span in v.items():
            if day not in WEEKDAYS:
                raise ValueError(f"unknown weekday '{day}', use {WEEKDAYS}")
            if span is not None:
                if len(span) != 2 or not all(re.fullmatch(r"\d{2}:\d{2}", s) for s in span):
                    raise ValueError(f"opening_hours.{day} must be ['HH:MM','HH:MM'] or null")
        return v

    def hours_for(self, day: date) -> Optional[tuple[time, time]]:
        if day in self.closed_dates:
            return None
        span = self.opening_hours.get(WEEKDAYS[day.weekday()])
        if not span:
            return None
        return time.fromisoformat(span[0]), time.fromisoformat(span[1])

    def service(self, service_id: str) -> Optional[Service]:
        for s in self.services:
            if s.id == service_id:
                return s
        return None


class TenantRegistry:
    def __init__(self, tenants: list[Tenant]):
        self.by_id = {t.id: t for t in tenants}
        self.by_phone_number_id = {t.whatsapp.phone_number_id: t for t in tenants}
        if len(self.by_id) != len(tenants):
            raise ValueError("duplicate tenant id")
        if len(self.by_phone_number_id) != len(tenants):
            raise ValueError("two tenants share the same whatsapp.phone_number_id")

    @classmethod
    def from_dir(cls, path: str | Path) -> "TenantRegistry":
        tenants = []
        for f in sorted(Path(path).glob("*.y*ml")):
            with open(f, encoding="utf-8") as fh:
                tenants.append(Tenant.model_validate(yaml.safe_load(fh)))
        return cls(tenants)

    def get(self, tenant_id: str) -> Optional[Tenant]:
        return self.by_id.get(tenant_id)

    def for_phone_number_id(self, phone_number_id: str) -> Optional[Tenant]:
        return self.by_phone_number_id.get(phone_number_id)

    def all(self) -> list[Tenant]:
        return list(self.by_id.values())
