"""LLM access. The model id comes from ANTHROPIC_MODEL (never hard-coded). No key/model => deterministic fallback mode."""
from __future__ import annotations

import logging

from app.config import get_settings

logger = logging.getLogger("payshield.llm")
_override = None
_cached = None


def set_chat_model(model) -> None:
    """Tests and local experiments inject a model (e.g. ScriptedChatModel)."""
    global _override
    _override = model


def llm_available() -> bool:
    s = get_settings()
    return _override is not None or bool(s.anthropic_api_key and s.anthropic_model)


def get_chat_model():
    global _cached
    if _override is not None:
        return _override
    s = get_settings()
    if not (s.anthropic_api_key and s.anthropic_model):
        return None
    if _cached is None:
        from langchain_anthropic import ChatAnthropic
        _cached = ChatAnthropic(model=s.anthropic_model, api_key=s.anthropic_api_key, temperature=0, max_tokens=1200, timeout=30, max_retries=1)
    return _cached


def model_name() -> str | None:
    if _override is not None:
        return getattr(_override, "model_name", type(_override).__name__)
    return get_settings().anthropic_model or None
