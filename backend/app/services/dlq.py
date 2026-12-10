"""Dead-letter queue operations. Replaying never bypasses safety rules: it re-enters the normal, idempotent pipeline."""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import PaymentStatus
from app.models import DeadLetter, OutboxEvent, Payment
from app.services import events, webhooks
from app.services.audit import record_audit


class DlqError(Exception):
    pass


def _load(session: Session, dlq_id: int) -> DeadLetter:
    item = session.scalars(select(DeadLetter).where(DeadLetter.id == dlq_id).with_for_update()).first()
    if item is None:
        raise KeyError(dlq_id)
    if item.status != "OPEN":
        raise DlqError(f"item is already {item.status}")
    return item


def replay(session: Session, dlq_id: int, actor: str) -> dict:
    """Returns {"after_commit": [("process"|"resolve"|"relay"|"webhooks", ref)]} for the caller to dispatch post-commit."""
    item = _load(session, dlq_id)
    after: list[tuple[str, str]] = []
    if item.source == "WEBHOOK":
        new = webhooks.replay(session, int(item.ref_id), actor)
        after.append(("webhooks", str(new.id)))
    elif item.source == "OUTBOX":
        ev = session.scalars(select(OutboxEvent).where(OutboxEvent.event_id == uuid.UUID(item.ref_id)).with_for_update()).first()
        if ev is None:
            raise DlqError("original outbox event no longer exists")
        ev.status, ev.attempts, ev.next_attempt_at, ev.last_error = "PENDING", 0, events.utcnow(), None
        after.append(("relay", item.ref_id))
    elif item.source == "RECOVERY":
        p = session.scalars(select(Payment).where(Payment.payment_id == item.ref_id)).first()
        if p is None:
            raise DlqError("payment not found")
        if p.status == PaymentStatus.REQUIRES_RECONCILIATION:
            after.append(("resolve", p.payment_id))           # re-ask the provider; never re-send the charge
        else:
            raise DlqError(f"payment is {p.status}; nothing to replay (use the manual retry endpoint for retryable failures)")
    elif item.source == "REFUND":
        after.append(("resolve_refund", item.ref_id))
    else:
        raise DlqError(f"source {item.source} cannot be replayed automatically")
    item.status, item.resolved_at, item.resolved_by, item.resolution = "REPLAYED", events.utcnow(), actor, "replayed"
    record_audit(session, "DLQ_REPLAYED", "dead_letter", dlq_id, {"source": item.source, "ref_id": item.ref_id}, actor=actor)
    return {"id": dlq_id, "source": item.source, "after_commit": after}


def discard(session: Session, dlq_id: int, actor: str, reason: str) -> dict:
    if not reason.strip():
        raise DlqError("a reason is required to discard a dead-letter item")
    item = _load(session, dlq_id)
    item.status, item.resolved_at, item.resolved_by, item.resolution = "DISCARDED", events.utcnow(), actor, reason[:500]
    record_audit(session, "DLQ_DISCARDED", "dead_letter", dlq_id, {"source": item.source, "ref_id": item.ref_id, "reason": reason}, actor=actor)
    return {"id": dlq_id, "status": "DISCARDED"}
