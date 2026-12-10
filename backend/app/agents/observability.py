"""LangSmith tracing with PII redaction. Tracing is OFF unless LANGSMITH_TRACING=true AND an API key is present; every input and
output is passed through `redact_payload` BEFORE it leaves the process (langsmith Client hide_inputs / hide_outputs)."""
from __future__ import annotations

import contextlib
import logging
import os

from app.agents.safety import PII_KEYS, redact_pii
from app.config import get_settings

logger = logging.getLogger("payshield.observability")


def redact_payload(obj, depth: int = 0):
    if depth > 8:
        return "[truncated]"
    if isinstance(obj, dict):
        return {k: ("[redacted]" if str(k).lower() in PII_KEYS else redact_payload(v, depth + 1)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_payload(v, depth + 1) for v in obj]
    if isinstance(obj, str):
        return redact_pii(obj)
    return obj


def tracing_enabled() -> bool:
    s = get_settings()
    return bool(s.langsmith_tracing and os.getenv("LANGSMITH_API_KEY"))


def build_client():
    """A LangSmith client whose inputs/outputs are redacted at the source. Returns None when tracing is disabled."""
    if not tracing_enabled():
        return None
    from langsmith import Client
    return Client(hide_inputs=redact_payload, hide_outputs=redact_payload)


@contextlib.contextmanager
def trace_context(agent: str, execution_id: str, actor: str | None):
    client = build_client()
    if client is None:
        yield None
        return
    from langsmith import tracing_context
    with tracing_context(enabled=True, client=client, project_name=get_settings().langsmith_project,
                         tags=["payshield", agent], metadata={"execution_id": execution_id, "agent": agent, "actor_role_only": bool(actor)}):
        yield client
