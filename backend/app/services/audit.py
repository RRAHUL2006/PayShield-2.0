from __future__ import annotations

from sqlalchemy.orm import Session

from app.logging_setup import request_id_var
from app.models import AuditLog


def record_audit(session: Session, action: str, entity_type: str, entity_id=None, details: dict | None = None,
                 actor: str = "system", role: str | None = None) -> AuditLog:
    """Append-only audit entry written inside the caller's transaction (so it commits or rolls back with the change)."""
    rid = request_id_var.get()
    row = AuditLog(actor=actor, action=action, entity_type=entity_type,
                   entity_id=str(entity_id) if entity_id is not None else None, details=details or {},
                   actor_role=role, request_id=None if rid == "-" else rid)
    session.add(row)
    return row
