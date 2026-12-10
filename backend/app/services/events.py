"""Transactional outbox + event relay + idempotent consumers.

Producer side: `emit()` inserts an `outbox_events` row in the SAME transaction as the business change, so a payment
change and its event are committed atomically (or neither is).

Relay side: `relay_batch()` claims due events with FOR UPDATE SKIP LOCKED (many workers can run safely), runs each
registered consumer exactly-once-effectively using the `processed_events` marker written in the consumer's own
transaction, retries with exponential backoff, and moves permanently failing events to the dead-letter queue.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Callable

from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import EventType
from app.db import session_scope
from app.logging_setup import log
from app.models import DeadLetter, OutboxEvent, ProcessedEvent

logger = logging.getLogger("payshield.events")
Consumer = Callable[[Session, OutboxEvent], None]
_CONSUMERS: dict[str, Consumer] = {}


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def webhook_type(event_type: str) -> str:
    """PAYMENT_SUCCEEDED -> payment.succeeded (v1-compatible webhook naming)."""
    head, _, tail = event_type.lower().partition("_")
    return f"{head}.{tail}" if tail else head


def emit(session: Session, event_type: str, aggregate_type: str, aggregate_id: str, payload: dict | None = None,
         dedupe_key: str | None = None) -> uuid.UUID | None:
    """Insert an outbox row inside the caller's transaction. Returns the event id (None if deduplicated)."""
    event_id = uuid.uuid4()
    stmt = pg_insert(OutboxEvent).values(
        event_id=event_id, event_type=event_type, aggregate_type=aggregate_type, aggregate_id=str(aggregate_id),
        payload=payload or {}, dedupe_key=dedupe_key, status="PENDING")
    if dedupe_key:
        stmt = stmt.on_conflict_do_nothing(index_elements=["dedupe_key"])
    result = session.execute(stmt.returning(OutboxEvent.event_id))
    return result.scalar_one_or_none()


def register_consumer(name: str, fn: Consumer) -> None:
    _CONSUMERS[name] = fn


def registered_consumers() -> dict[str, Consumer]:
    return dict(_CONSUMERS)


def backoff_seconds(attempts: int, base: float = 2.0, cap: float = 300.0) -> float:
    return min(base * (2 ** max(attempts - 1, 0)), cap)


def relay_batch(batch_size: int = 50, now: dt.datetime | None = None, lease_seconds: int = 60) -> dict:
    """Claim and process due outbox events. Safe to run concurrently from several workers."""
    s = get_settings()
    now = now or utcnow()
    with session_scope() as session:
        rows = session.scalars(
            select(OutboxEvent).where(
                ((OutboxEvent.status == "PENDING") & (OutboxEvent.next_attempt_at <= now)) |
                ((OutboxEvent.status == "PROCESSING") & (OutboxEvent.lease_expires_at < now)))
            .order_by(OutboxEvent.id).limit(batch_size).with_for_update(skip_locked=True)).all()
        claimed = []
        for ev in rows:
            ev.status = "PROCESSING"
            ev.lease_expires_at = now + dt.timedelta(seconds=lease_seconds)
            claimed.append(ev.id)
    stats = {"claimed": len(claimed), "published": 0, "retried": 0, "dead": 0}
    for ev_id in claimed:
        outcome = _process_one(ev_id, s.outbox_max_attempts, now)
        stats[outcome] += 1
    return stats


def _process_one(ev_id: int, max_attempts: int, now: dt.datetime) -> str:
    with session_scope() as session:
        ev = session.get(OutboxEvent, ev_id)
        snapshot = (ev.event_id, ev.event_type, ev.aggregate_id, ev.attempts)
    error: str | None = None
    for name, fn in list(_CONSUMERS.items()):
        try:
            with session_scope() as session:
                ev = session.get(OutboxEvent, ev_id)
                marker = session.execute(
                    pg_insert(ProcessedEvent).values(consumer=name, event_id=ev.event_id)
                    .on_conflict_do_nothing().returning(ProcessedEvent.consumer)).scalar_one_or_none()
                if marker is None:
                    continue                         # already processed by this consumer (redelivery) -> no second effect
                fn(session, ev)                      # effect + marker commit together
        except Exception as exc:                     # noqa: BLE001 - consumer failure must not kill the relay
            error = f"{name}: {exc}"[:500]
            log(logger, logging.WARNING, "consumer failed", consumer=name, event_id=str(snapshot[0]), error=error)
            break
    with session_scope() as session:
        ev = session.get(OutboxEvent, ev_id)
        if error is None:
            ev.status, ev.published_at, ev.lease_expires_at, ev.last_error = "PUBLISHED", utcnow(), None, None
            return "published"
        ev.attempts += 1
        ev.last_error = error
        if ev.attempts >= max_attempts:
            ev.status = "FAILED"
            ev.lease_expires_at = None
            _dead_letter(session, "OUTBOX", str(ev.event_id), {"event_type": ev.event_type, "aggregate_id": ev.aggregate_id,
                                                              "payload": ev.payload}, error, ev.attempts)
            return "dead"
        ev.status = "PENDING"
        ev.lease_expires_at = None
        ev.next_attempt_at = now + dt.timedelta(seconds=backoff_seconds(ev.attempts))
        return "retried"


def _dead_letter(session: Session, source: str, ref_id: str, payload: dict, error: str, attempts: int) -> None:
    stmt = pg_insert(DeadLetter).values(source=source, ref_id=ref_id, payload=payload, error=error, attempts=attempts)
    stmt = stmt.on_conflict_do_update(constraint="uq_dead_letter_queue_source_ref",
                                      set_={"error": error, "attempts": attempts, "status": "OPEN", "resolved_at": None, "resolved_by": None})
    session.execute(stmt)


def dead_letter(session: Session, source: str, ref_id: str, payload: dict, error: str, attempts: int = 0) -> None:
    _dead_letter(session, source, ref_id, payload, error, attempts)


# ───────────────────────── default consumers ─────────────────────────
def webhook_fanout(session: Session, ev: OutboxEvent) -> None:
    """Create one delivery row per subscribed endpoint. Unique (endpoint,event) makes redelivery a no-op."""
    from app.models import WebhookDelivery, WebhookEndpoint
    if ev.event_type in EventType.INTERNAL_ONLY:
        return
    wtype = webhook_type(ev.event_type)
    endpoints = session.scalars(select(WebhookEndpoint).where(WebhookEndpoint.enabled.is_(True))).all()
    for ep in endpoints:
        subs = {webhook_type(x) if x.isupper() else x for x in (ep.event_types or [])}
        if subs and wtype not in subs:
            continue
        session.execute(pg_insert(WebhookDelivery).values(
            endpoint_id=ep.id, event_id=ev.event_id, event_type=wtype,
            payload={"event_id": str(ev.event_id), "aggregate_id": ev.aggregate_id, **ev.payload},
            status="PENDING").on_conflict_do_nothing())


def activity_feed(session: Session, ev: OutboxEvent) -> None:
    """Best-effort Redis list feeding the dashboard's 'recent operational events' (never blocks the pipeline)."""
    try:
        import json
        from redis import Redis
        r = Redis.from_url(get_settings().redis_url, socket_connect_timeout=0.5, socket_timeout=0.5)
        r.lpush("payshield:recent_events", json.dumps({"event_id": str(ev.event_id), "type": ev.event_type,
                                                      "aggregate_id": ev.aggregate_id, "at": utcnow().isoformat()}))
        r.ltrim("payshield:recent_events", 0, 199)
    except Exception:  # noqa: BLE001
        pass


def register_default_consumers() -> None:
    register_consumer("webhook_fanout", webhook_fanout)
    register_consumer("activity_feed", activity_feed)
    try:
        from app.services.reconciliation import recon_escalation
        register_consumer("recon_escalation", recon_escalation)
    except ImportError:
        pass
