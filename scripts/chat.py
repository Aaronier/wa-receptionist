"""Chat with a tenant's bot in your terminal - no WhatsApp or Meta account needed.

Uses the real LLM (set LLM_PROVIDER / LLM_MODEL / LLM_API_KEY), a local SQLite DB and
prints what would be sent on WhatsApp. Good for testing prompts, FAQs and booking flows.

    python scripts/chat.py st-marys
    python scripts/chat.py st-marys --as 233241112222      # pretend to be another customer
    python scripts/chat.py st-marys --as 233200000000      # a staff number: try /today, /r, /bot
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent import Receptionist  # noqa: E402
from app.config import load_settings  # noqa: E402
from app.db import make_session_factory  # noqa: E402
from app.llm import make_llm  # noqa: E402
from app.tenants import TenantRegistry  # noqa: E402
from app.whatsapp import ConsoleSender  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("tenant")
    p.add_argument("--as", dest="wa_id", default="233240000001", help="customer number")
    p.add_argument("--name", default="Test Customer")
    p.add_argument("--db", default="sqlite:///./data/chat-sim.db")
    args = p.parse_args()

    settings = load_settings()
    if not settings.llm_api_key and settings.llm_provider == "anthropic":
        sys.exit("Set LLM_API_KEY (and optionally LLM_PROVIDER / LLM_MODEL) first.")
    registry = TenantRegistry.from_dir(settings.tenants_dir)
    tenant = registry.get(args.tenant)
    if tenant is None:
        sys.exit(f"Unknown tenant '{args.tenant}'. Available: {[t.id for t in registry.all()]}")

    llm = make_llm(settings.llm_provider, settings.llm_api_key, settings.llm_model,
                   settings.llm_max_tokens, settings.llm_base_url)
    agent = Receptionist(settings, llm, ConsoleSender(), make_session_factory(args.db))
    print(f"Chatting with {tenant.name} as +{args.wa_id}. Ctrl+C to quit.\n")
    try:
        while True:
            text = input("You: ").strip()
            if text:
                agent.handle(tenant, args.wa_id, args.name, "text", text)
    except (KeyboardInterrupt, EOFError):
        print()


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parents[1])
    main()
