"""Runtime settings, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    database_url: str = "sqlite:///./data/receptionist.db"
    tenants_dir: str = "./tenants"

    # Meta / WhatsApp Cloud API
    verify_token: str = ""          # any secret string, also entered in the Meta app webhook settings
    app_secret: str = ""            # Meta app secret, used to verify X-Hub-Signature-256
    graph_version: str = "v25.0"
    allow_unsigned_webhooks: bool = False  # only for local testing

    # LLM
    llm_provider: str = "anthropic"  # "anthropic" or "openai" (any OpenAI-compatible API)
    llm_model: str = "claude-haiku-5-5"
    llm_api_key: str = ""
    llm_base_url: str = ""           # optional override, e.g. https://api.groq.com/openai/v1
    llm_max_tokens: int = 700
    llm_fallback_model: str = ""     # optional second model (same provider/key), used when the main one fails

    # Behaviour
    admin_key: str = ""
    history_messages: int = 14       # how many past messages the bot sees
    # Bot pauses in a chat only while staff are typing there (app or /r); 0 = bot never pauses
    staff_takeover_minutes: int = 30
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 60

    # Privacy page (/privacy) and data retention
    operator_name: str = "FiT Consult"
    operator_email: str = ""
    operator_address: str = ""
    retention_days: int = 365          # chats and past bookings older than this are deleted


def load_settings() -> Settings:
    e = os.environ.get
    return Settings(
        database_url=e("DATABASE_URL", Settings.database_url),
        tenants_dir=e("TENANTS_DIR", Settings.tenants_dir),
        verify_token=e("WA_VERIFY_TOKEN", ""),
        app_secret=e("WA_APP_SECRET", ""),
        graph_version=e("WA_GRAPH_VERSION", Settings.graph_version),
        allow_unsigned_webhooks=_bool(e("ALLOW_UNSIGNED_WEBHOOKS")),
        llm_provider=e("LLM_PROVIDER", Settings.llm_provider).lower(),
        llm_model=e("LLM_MODEL", Settings.llm_model),
        llm_api_key=e("LLM_API_KEY", ""),
        llm_base_url=e("LLM_BASE_URL", ""),
        llm_max_tokens=int(e("LLM_MAX_TOKENS", str(Settings.llm_max_tokens))),
        llm_fallback_model=e("LLM_FALLBACK_MODEL", ""),
        admin_key=e("ADMIN_KEY", ""),
        history_messages=int(e("HISTORY_MESSAGES", str(Settings.history_messages))),
        staff_takeover_minutes=int(e("STAFF_TAKEOVER_MINUTES", str(Settings.staff_takeover_minutes))),
        scheduler_enabled=_bool(e("SCHEDULER_ENABLED"), True),
        scheduler_interval_seconds=int(e("SCHEDULER_INTERVAL_SECONDS", "60")),
        operator_name=e("OPERATOR_NAME", Settings.operator_name),
        operator_email=e("OPERATOR_EMAIL", ""),
        operator_address=e("OPERATOR_ADDRESS", ""),
        retention_days=int(e("RETENTION_DAYS", str(Settings.retention_days))),
    )
