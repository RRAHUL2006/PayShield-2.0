"""Payment creation (idempotent) and the single choke point for status changes."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import EventType, PaymentStatus
from app.engine import InvalidTransition, get_engine
from app.models import Customer, IdempotencyRecord, Payment, PaymentEvent
from app.services import events
from app.services.audit import record_audit


class PaymentNotFound(Exception):
    pass


class ValidationFailed(Exception):
    pass


class IdempotencyConflict(Exception):
    pass


class UnsafeTransition(Exception):
    """Raised when a change would claim success without a confirmed provider outcome."""


STATUS_EVENT = {
    PaymentStatus.VALIDATED: EventType.PAYMENT_VALIDATED, PaymentStatus.PROCESSING: EventType.PAYMENT_PROCESSING,
    PaymentStatus.PENDING: EventType.PAYMENT_PENDING, PaymentStatus.SUCCEEDED: EventType.PAYMENT_SUCCEEDED,
    PaymentStatus.FAILED: EventType.PAYMENT_FAILED, PaymentStatus.REQUIRES_RECONCILIATION: EventType.PAYMENT_REQUIRES_RECONCILIATION,
}


def fingerprint(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def new_payment_id() -> str:
    return "PAY-" + uuid.uuid4().hex[:16].upper()


def lock_payment(session: Session, payment_id: str) -> Payment:
    p = session.scalars(select(Payment).where(Payment.payment_id == payment_id).with_for_update()).first()
    if p is None:
        raise PaymentNotFound(payment_id)
    return p


def get_payment(session: Session, payment_id: str) -> Payment:
    p = session.scalars(select(Payment).where(Payment.payment_id == payment_id)).first()
    if p is None:
        raise PaymentNotFound(payment_id)
    return p


def event_payload(p: Payment, **extra) -> dict:
    """Webhook/event payloads deliberately omit customer name/e-mail (data minimisation)."""
    return {"payment_id": p.payment_id, "status": p.status, "amount_paise": p.amount_paise, "currency": p.currency,
            "method": p.method, "provider_id": p.provider_id, "provider_reference": p.provider_reference,
            "failure_code": p.failure_code, "refunded_paise": p.refunded_paise, **extra}


def change_status(session: Session, payment: Payment, new_status: str, *, actor: str = "system",
                  data: dict | None = None, event_type: str | None = None, expected_version: int | None = None) -> Payment:
    """Validate the transition with the C++ engine, persist it, and write history + audit + outbox in one transaction."""
    if expected_version is not None and payment.version != expected_version:
        raise InvalidTransition(payment.status, new_status)      # stale writer (optimistic concurrency)
    prev = payment.status
    get_engine().assert_transition(prev, new_status)
    if new_status in PaymentStatus.CAPTURED and not payment.provider_reference:
        raise UnsafeTransition(f"{payment.payment_id}: cannot move to {new_status} without a confirmed provider reference")
    now = events.utcnow()
    payment.status = new_status
    payment.version += 1
    payment.updated_at = now
    if new_status in (PaymentStatus.SUCCEEDED, PaymentStatus.FAILED, PaymentStatus.REFUNDED) and payment.completed_at is None:
        payment.completed_at = now
        payment.latency_ms = round((now - payment.created_at).total_seconds() * 1000, 1)
    etype = event_type or STATUS_EVENT.get(new_status, f"PAYMENT_{new_status}")
    session.add(PaymentEvent(payment_id=payment.payment_id, event_type=etype, previous_status=prev, new_status=new_status,
                             event_data=data or {}))
    events.emit(session, etype, "payment", payment.payment_id, event_payload(payment, previous_status=prev, **(data or {})),
                dedupe_key=f"{payment.payment_id}:v{payment.version}:{etype}")
    record_audit(session, "PAYMENT_STATUS_CHANGED", "payment", payment.payment_id,
                 {"from": prev, "to": new_status, **(data or {})}, actor=actor)
    session.flush()
    return payment


def create_payment(session: Session, *, customer_name: str, customer_email: str, amount_paise: int, currency: str,
                   method: str, idempotency_key: str, actor: str = "system", sandbox_scenario: str | None = None,
                   strategy: str | None = None) -> tuple[Payment, bool]:
    """Validate, deduplicate and persist a payment as VALIDATED. Returns (payment, replayed)."""
    settings = get_settings()
    ok, message = get_engine().validate_payment(amount_paise, currency, method)
    if not ok:
        raise ValidationFailed(message)
    if sandbox_scenario and not settings.sandbox_mode:
        raise ValidationFailed("sandbox scenarios are disabled outside sandbox mode")
    fp = fingerprint({"n": customer_name, "e": customer_email.lower(), "a": amount_paise, "c": currency, "m": method,
                      "s": sandbox_scenario, "st": strategy})
    inserted = session.execute(
        pg_insert(IdempotencyRecord).values(scope="payment.create", key=idempotency_key, request_fingerprint=fp)
        .on_conflict_do_nothing(constraint="uq_idempotency_records_scope_key").returning(IdempotencyRecord.id)).scalar_one_or_none()
    if inserted is None:
        rec = session.scalars(select(IdempotencyRecord).where(
            IdempotencyRecord.scope == "payment.create", IdempotencyRecord.key == idempotency_key)).one()
        if rec.request_fingerprint != fp:
            raise IdempotencyConflict("Idempotency key was already used with different request details")
        if rec.resource_id is None:
            raise IdempotencyConflict("A request with this idempotency key is still in progress")
        return get_payment(session, rec.resource_id), True

    session.execute(pg_insert(Customer).values(email=customer_email.lower(), name=customer_name).on_conflict_do_nothing(index_elements=["email"]))
    customer = session.scalars(select(Customer).where(Customer.email == customer_email.lower())).one()
    payment = Payment(payment_id=new_payment_id(), idempotency_key=idempotency_key, request_fingerprint=fp,
                      customer_id=customer.id, customer_name=customer_name, customer_email=customer_email.lower(),
                      amount_paise=amount_paise, currency=currency, method=method, status=PaymentStatus.CREATED,
                      sandbox_scenario=sandbox_scenario, routing_strategy=strategy)
    session.add(payment)
    session.flush()
    session.add(PaymentEvent(payment_id=payment.payment_id, event_type=EventType.PAYMENT_CREATED, new_status=PaymentStatus.CREATED,
                             event_data={"method": method}))
    events.emit(session, EventType.PAYMENT_CREATED, "payment", payment.payment_id, event_payload(payment),
                dedupe_key=f"{payment.payment_id}:created")
    record_audit(session, "PAYMENT_CREATED", "payment", payment.payment_id,
                 {"amount_paise": amount_paise, "currency": currency, "method": method}, actor=actor)
    change_status(session, payment, PaymentStatus.VALIDATED, actor=actor)
    rec = session.scalars(select(IdempotencyRecord).where(
        IdempotencyRecord.scope == "payment.create", IdempotencyRecord.key == idempotency_key)).one()
    rec.resource_id, rec.status = payment.payment_id, "COMPLETED"
    return payment, False
