"""SQLAlchemy 2.0 ORM models. Existing v1 tables keep their names and columns; v2 adds columns/tables via Alembic."""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Computed, DateTime, Float, ForeignKey, Index,
                        Integer, MetaData, Numeric, String, Text, UniqueConstraint, func, text)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.constants import (ApprovalKind, ApprovalStatus, PaymentStatus, RefundStatus, Role, Strategy)

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _in(col: str, values) -> str:
    return f"{col} IN (" + ",".join(f"'{v}'" for v in values) + ")"


def now_col(**kw):
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, **kw)


def jsonb(default: str = "'{}'::jsonb"):
    return mapped_column(JSONB, server_default=text(default), nullable=False)


# ───────────────────────────── identity & access ─────────────────────────────
class User(Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(_in("role", Role.ALL), name="role_valid"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False, server_default="")
    password_hash: Mapped[str] = mapped_column(String(100), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    approval_limit_paise: Mapped[int | None] = mapped_column(BigInteger)  # NULL = may not approve money movement
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[dt.datetime] = now_col()
    last_login_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (CheckConstraint(_in("role", Role.ALL), name="role_valid"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(16), unique=True, nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 of the full key; key shown once
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_by: Mapped[str | None] = mapped_column(String(254))
    created_at: Mapped[dt.datetime] = now_col()
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class Customer(Base):
    __tablename__ = "customers"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[dt.datetime] = now_col()


# ───────────────────────────── providers & routing ─────────────────────────────
class Provider(Base):
    __tablename__ = "providers"
    provider_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    base_url: Mapped[str] = mapped_column(String(300), nullable=False)
    supported_currencies: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[\"INR\"]'::jsonb"))
    supported_methods: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[\"UPI\",\"Card\",\"Net Banking\",\"Wallet\"]'::jsonb"))
    cost_paise: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    base_latency_ms: Mapped[int] = mapped_column(Integer, nullable=False, server_default="200")
    target_success_rate: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False, server_default="95")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Capabilities decide which recovery actions are safe after an unknown outcome.
    idempotent_execution: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    authoritative_lookup: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[dt.datetime] = now_col()
    updated_at: Mapped[dt.datetime] = now_col()


class ProviderMetric(Base):
    __tablename__ = "provider_metrics"
    __table_args__ = (Index("ix_provider_metrics_provider_time", "provider_id", "recorded_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    provider_id: Mapped[str] = mapped_column(ForeignKey("providers.provider_id"), nullable=False)
    recorded_at: Mapped[dt.datetime] = now_col()
    window_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default="3600")
    requests: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    successes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    success_rate: Mapped[float | None] = mapped_column(Float)
    avg_latency_ms: Mapped[float | None] = mapped_column(Float)
    p95_latency_ms: Mapped[float | None] = mapped_column(Float)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    circuit_state: Mapped[str] = mapped_column(String(12), nullable=False, server_default="CLOSED")
    source: Mapped[str] = mapped_column(String(20), nullable=False, server_default="health_check")


class CircuitBreakerState(Base):
    __tablename__ = "circuit_breaker_states"
    __table_args__ = (CheckConstraint(_in("state", ("CLOSED", "OPEN", "HALF_OPEN")), name="state_valid"),)
    provider_id: Mapped[str] = mapped_column(ForeignKey("providers.provider_id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(12), nullable=False, server_default="CLOSED")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    opened_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_failure_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    half_open_in_flight: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    updated_at: Mapped[dt.datetime] = now_col()


class RoutingPolicy(Base):
    __tablename__ = "routing_policies"
    __table_args__ = (
        CheckConstraint(_in("strategy", Strategy.ALL), name="strategy_valid"),
        Index("uq_routing_policies_one_active", "active", unique=True, postgresql_where=text("active")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    strategy: Mapped[str] = mapped_column(String(20), nullable=False)
    weights: Mapped[dict] = jsonb()
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    created_by: Mapped[str] = mapped_column(String(254), nullable=False, server_default="system")
    created_at: Mapped[dt.datetime] = now_col()


class SystemSetting(Base):
    __tablename__ = "system_settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False, server_default="system")
    updated_at: Mapped[dt.datetime] = now_col()


# ───────────────────────────── payments ─────────────────────────────
class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint(_in("status", PaymentStatus.ALL), name="status_valid"),
        # A captured payment must carry the provider's confirmation reference.
        CheckConstraint(f"NOT ({_in('status', PaymentStatus.CAPTURED)}) OR provider_reference IS NOT NULL",
                        name="captured_has_provider_ref"),
        CheckConstraint("refunded_paise >= 0 AND refunded_paise <= amount_paise", name="refund_within_amount"),
        Index("ix_payments_created_at", "created_at"),
        Index("ix_payments_status", "status"),
        Index("ix_payments_status_updated", "status", "updated_at"),
        Index("ix_payments_customer_email", "customer_email"),
        Index("ix_payments_provider_reference", "provider_reference"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"))
    customer_name: Mapped[str] = mapped_column(String(120), nullable=False)
    customer_email: Mapped[str] = mapped_column(String(254), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    method: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(30), nullable=False)
    provider_id: Mapped[str | None] = mapped_column(String(20))
    provider_reference: Mapped[str | None] = mapped_column(String(100))
    routing_strategy: Mapped[str | None] = mapped_column(String(20))
    sandbox_scenario: Mapped[str | None] = mapped_column(String(40))
    failure_code: Mapped[str | None] = mapped_column(String(80))
    refunded_paise: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    latency_ms: Mapped[float | None] = mapped_column(Float)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")  # optimistic locking
    extra: Mapped[dict] = jsonb()
    created_at: Mapped[dt.datetime] = now_col()
    updated_at: Mapped[dt.datetime] = now_col()


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint("payment_id", "attempt_number", name="uq_payment_attempts_payment_attempt"),
        CheckConstraint(_in("status", ("STARTED", "SUCCEEDED", "FAILED", "UNKNOWN")), name="status_valid"),
        Index("ix_payment_attempts_provider_started", "provider_id", "started_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_id: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    # Provider-facing idempotency key. Same logical payment => same payment_id; each attempt has its own key.
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(100))
    failure_code: Mapped[str | None] = mapped_column(String(80))
    failure_category: Mapped[str | None] = mapped_column(String(40))
    retryable: Mapped[bool | None] = mapped_column(Boolean)
    http_status: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[float | None] = mapped_column(Float)
    routing_decision: Mapped[dict] = jsonb()
    started_at: Mapped[dt.datetime] = now_col()
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class PaymentEvent(Base):
    """Per-payment timeline (v1 table, retained). The outbox is the delivery mechanism; this is the history view."""
    __tablename__ = "payment_events"
    __table_args__ = (Index("ix_payment_events_payment_created", "payment_id", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    previous_status: Mapped[str | None] = mapped_column(String(30))
    new_status: Mapped[str | None] = mapped_column(String(30))
    event_data: Mapped[dict] = jsonb()
    created_at: Mapped[dt.datetime] = now_col()


class FailureReason(Base):
    __tablename__ = "failure_reasons"
    __table_args__ = (Index("ix_failure_reasons_category", "category"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), nullable=False)
    failure_code: Mapped[str] = mapped_column(String(80), nullable=False)
    category: Mapped[str] = mapped_column(String(60), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[dt.datetime] = now_col()


class RetryAttempt(Base):
    """v1 table, retained: one row per scheduled retry (now with schedule + execution timestamps)."""
    __tablename__ = "retry_attempts"
    __table_args__ = (
        UniqueConstraint("payment_id", "idempotency_key", name="uq_retry_attempts_payment_key"),
        UniqueConstraint("payment_id", "attempt_number", name="uq_retry_attempts_payment_attempt"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="SCHEDULED")
    failure_code: Mapped[str | None] = mapped_column(String(80))
    reason: Mapped[str | None] = mapped_column(String(120))
    scheduled_for: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    executed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = now_col()


class RecoveryLog(Base):
    __tablename__ = "recovery_logs"
    __table_args__ = (Index("ix_recovery_logs_payment", "payment_id", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), nullable=False)
    attempt_number: Mapped[int | None] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    classification: Mapped[str | None] = mapped_column(String(40))
    details: Mapped[dict] = jsonb()
    created_at: Mapped[dt.datetime] = now_col()


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("scope", "key", name="uq_idempotency_records_scope_key"),
                      CheckConstraint(_in("status", ("IN_PROGRESS", "COMPLETED")), name="status_valid"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    scope: Mapped[str] = mapped_column(String(40), nullable=False)
    key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="IN_PROGRESS")
    resource_id: Mapped[str | None] = mapped_column(String(60))
    response_body: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[dt.datetime] = now_col()


# ───────────────────────────── events / outbox / dlq ─────────────────────────────
class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(_in("status", ("PENDING", "PROCESSING", "PUBLISHED", "FAILED")), name="status_valid"),
        Index("ix_outbox_events_due", "status", "next_attempt_at"),
        Index("ix_outbox_events_aggregate", "aggregate_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), unique=True, nullable=False, default=uuid.uuid4)
    event_type: Mapped[str] = mapped_column(String(60), nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(30), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(60), nullable=False)
    payload: Mapped[dict] = jsonb()
    dedupe_key: Mapped[str | None] = mapped_column(String(160), unique=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime] = now_col()
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = now_col()
    published_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class ProcessedEvent(Base):
    """Consumer-side dedupe: (consumer, event) is inserted in the same transaction as the consumer's effect."""
    __tablename__ = "processed_events"
    consumer: Mapped[str] = mapped_column(String(60), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    processed_at: Mapped[dt.datetime] = now_col()


class DeadLetter(Base):
    __tablename__ = "dead_letter_queue"
    __table_args__ = (
        CheckConstraint(_in("status", ("OPEN", "REPLAYED", "DISCARDED")), name="status_valid"),
        UniqueConstraint("source", "ref_id", name="uq_dead_letter_queue_source_ref"),
        Index("ix_dead_letter_queue_status", "status", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(30), nullable=False)  # WEBHOOK | OUTBOX | RECOVERY | REFUND
    ref_id: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict] = jsonb()
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="OPEN")
    created_at: Mapped[dt.datetime] = now_col()
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[str | None] = mapped_column(String(254))
    resolution: Mapped[str | None] = mapped_column(Text)


# ───────────────────────────── webhooks ─────────────────────────────
class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(String(120), nullable=False, server_default="")
    secret: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    event_types: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))  # [] = all
    created_by: Mapped[str | None] = mapped_column(String(254))
    created_at: Mapped[dt.datetime] = now_col()


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        CheckConstraint(_in("status", ("PENDING", "PROCESSING", "RETRY", "DELIVERED", "FAILED", "DEAD")), name="status_valid"),
        Index("ix_webhook_deliveries_due", "status", "next_attempt_at"),
        # at most one *original* delivery per (endpoint, event): redelivery of the same outbox event is a no-op
        Index("uq_webhook_deliveries_original", "endpoint_id", "event_id", unique=True, postgresql_where=text("replay_of IS NULL")),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    endpoint_id: Mapped[int] = mapped_column(ForeignKey("webhook_endpoints.id"), nullable=False)
    event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[dt.datetime] = now_col()
    lease_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_http_status: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(Text)
    replay_of: Mapped[int | None] = mapped_column(ForeignKey("webhook_deliveries.id"))
    created_at: Mapped[dt.datetime] = now_col()
    delivered_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


# ───────────────────────────── refunds & approvals ─────────────────────────────
class Refund(Base):
    """v1 `refunds` table, extended into the refund-request lifecycle (no data loss; old SUCCESS -> COMPLETED)."""
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="amount_positive"),
        CheckConstraint(_in("status", RefundStatus.ALL), name="status_valid"),
        Index("ix_refunds_payment", "payment_id", "status"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    refund_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default=RefundStatus.PENDING_APPROVAL)
    reason: Mapped[str] = mapped_column(String(300), nullable=False, server_default="")
    requested_by: Mapped[str] = mapped_column(String(254), nullable=False, server_default="system")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    request_fingerprint: Mapped[str | None] = mapped_column(String(64))
    approval_request_id: Mapped[str | None] = mapped_column(String(40))
    provider_refund_reference: Mapped[str | None] = mapped_column(String(100))
    evidence: Mapped[dict] = jsonb()
    failure_reason: Mapped[str | None] = mapped_column(Text)
    workflow_thread_id: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[dt.datetime] = now_col()
    updated_at: Mapped[dt.datetime] = now_col()
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class RefundAttempt(Base):
    __tablename__ = "refund_attempts"
    __table_args__ = (
        UniqueConstraint("refund_id", "attempt_number", name="uq_refund_attempts_refund_attempt"),
        CheckConstraint(_in("status", ("STARTED", "SUCCEEDED", "FAILED", "UNKNOWN")), name="status_valid"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    refund_id: Mapped[str] = mapped_column(ForeignKey("refunds.refund_id"), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    provider_id: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(100))
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[dt.datetime] = now_col()
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    __table_args__ = (
        CheckConstraint(_in("status", ApprovalStatus.ALL), name="status_valid"),
        CheckConstraint(_in("kind", ApprovalKind.ALL), name="kind_valid"),
        CheckConstraint("status <> 'REJECTED' OR rejection_reason IS NOT NULL", name="rejection_has_reason"),
        CheckConstraint("status IN ('PENDING','EXPIRED') OR (reviewer_email IS NOT NULL AND reviewed_at IS NOT NULL)",
                        name="decision_has_reviewer"),
        Index("ix_approval_requests_status_expiry", "status", "expires_at"),
        Index("ix_approval_requests_entity", "entity_type", "entity_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(30), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(60), nullable=False)
    params: Mapped[dict] = jsonb()
    params_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_paise: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="PENDING")
    required_role: Mapped[str] = mapped_column(String(20), nullable=False, server_default=Role.APPROVER)
    authorization_scope: Mapped[str] = mapped_column(String(60), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(254), nullable=False)
    requested_at: Mapped[dt.datetime] = now_col()
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reviewer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    reviewer_email: Mapped[str | None] = mapped_column(String(254))
    reviewed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    decision_notes: Mapped[str | None] = mapped_column(Text)
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    workflow_thread_id: Mapped[str | None] = mapped_column(String(80))
    execution_status: Mapped[str] = mapped_column(String(15), nullable=False, server_default="NOT_STARTED")
    executed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


# ───────────────────────────── reconciliation ─────────────────────────────
class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False, server_default="provider-statement.csv")
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    matched_rows: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    missing_rows: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    mismatch_rows: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[dt.datetime] = now_col()
    # v2
    provider_id: Mapped[str | None] = mapped_column(String(20))
    trigger: Mapped[str] = mapped_column(String(20), nullable=False, server_default="CSV_IMPORT")
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="COMPLETED")
    duplicate_rows: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    cases_opened: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    auto_resolved: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    escalated: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


class ReconciliationItem(Base):
    __tablename__ = "reconciliation_items"
    __table_args__ = (Index("ix_recon_items_run", "run_id", "result"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("reconciliation_runs.id", ondelete="CASCADE"), nullable=False)
    payment_id: Mapped[str | None] = mapped_column(String(40))
    provider_reference: Mapped[str | None] = mapped_column(String(100))
    internal_amount_paise: Mapped[int | None] = mapped_column(BigInteger)
    provider_amount_paise: Mapped[int | None] = mapped_column(BigInteger)
    internal_status: Mapped[str | None] = mapped_column(String(30))
    provider_status: Mapped[str | None] = mapped_column(String(30))
    result: Mapped[str] = mapped_column(String(30), nullable=False)
    details: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    created_at: Mapped[dt.datetime] = now_col()


class ReconciliationCase(Base):
    __tablename__ = "reconciliation_cases"
    __table_args__ = (
        CheckConstraint(_in("status", ("OPEN", "AUTO_RESOLVED", "ESCALATED", "RESOLVED", "DISMISSED")), name="status_valid"),
        Index("uq_reconciliation_cases_active", "payment_id", "case_type", unique=True,
              postgresql_where=text("status IN ('OPEN','ESCALATED') AND payment_id IS NOT NULL")),
        Index("ix_reconciliation_cases_status", "status", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    case_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("reconciliation_runs.id", ondelete="SET NULL"))
    payment_id: Mapped[str | None] = mapped_column(String(40))
    provider_id: Mapped[str | None] = mapped_column(String(20))
    provider_reference: Mapped[str | None] = mapped_column(String(100))
    case_type: Mapped[str] = mapped_column(String(30), nullable=False)
    status: Mapped[str] = mapped_column(String(15), nullable=False, server_default="OPEN")
    internal_snapshot: Mapped[dict] = jsonb()
    provider_snapshot: Mapped[dict] = jsonb()
    evidence: Mapped[dict] = jsonb()
    resolution: Mapped[str | None] = mapped_column(Text)
    resolved_by: Mapped[str | None] = mapped_column(String(254))
    history: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    created_at: Mapped[dt.datetime] = now_col()
    updated_at: Mapped[dt.datetime] = now_col()
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


# ───────────────────────────── audit / risk / simulator ─────────────────────────────
class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (Index("ix_audit_logs_created", "created_at"), Index("ix_audit_logs_entity", "entity_type", "entity_id"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor: Mapped[str] = mapped_column(String(254), nullable=False, server_default="system")
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_id: Mapped[str | None] = mapped_column(String(120))
    details: Mapped[dict] = jsonb()
    created_at: Mapped[dt.datetime] = now_col()
    actor_role: Mapped[str | None] = mapped_column(String(20))
    request_id: Mapped[str | None] = mapped_column(String(64))


class RiskAssessment(Base):
    __tablename__ = "risk_assessments"
    __table_args__ = (CheckConstraint("score BETWEEN 0 AND 100", name="score_range"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey("payments.payment_id"), unique=True, nullable=False)
    score: Mapped[int] = mapped_column(Integer, nullable=False)
    level: Mapped[str] = mapped_column(String(20), nullable=False)
    reasons: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    assessed_at: Mapped[dt.datetime] = now_col()


class TrafficSimulationRun(Base):
    __tablename__ = "traffic_simulation_runs"
    __table_args__ = (Index("ix_traffic_simulation_runs_created", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    requested_count: Mapped[int] = mapped_column(Integer, nullable=False)
    completed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    successful_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    success_rate_target: Mapped[float] = mapped_column(Numeric(5, 2), nullable=False)
    routing_strategy: Mapped[str] = mapped_column(String(30), nullable=False)
    results: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    created_at: Mapped[dt.datetime] = now_col()
    # v2
    status: Mapped[str] = mapped_column(String(12), nullable=False, server_default="COMPLETED")
    config: Mapped[dict] = jsonb()
    report: Mapped[dict] = jsonb()
    started_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


# ───────────────────────────── agents & knowledge ─────────────────────────────
class AgentExecution(Base):
    __tablename__ = "agent_executions"
    __table_args__ = (Index("ix_agent_executions_created", "created_at"), Index("ix_agent_executions_agent", "agent_name", "created_at"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    execution_id: Mapped[str] = mapped_column(String(40), unique=True, nullable=False)
    agent_name: Mapped[str] = mapped_column(String(40), nullable=False)
    thread_id: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(15), nullable=False)  # COMPLETED | FAILED | INTERRUPTED
    mode: Mapped[str] = mapped_column(String(15), nullable=False)    # llm | fallback
    input_summary: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    output_summary: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    tool_calls: Mapped[list] = mapped_column(JSONB, nullable=False, server_default=text("'[]'::jsonb"))
    model: Mapped[str | None] = mapped_column(String(80))
    duration_ms: Mapped[float | None] = mapped_column(Float)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(String(254))
    created_at: Mapped[dt.datetime] = now_col()


class AgentWorkflow(Base):
    """Index of LangGraph threads. The graph state itself lives in LangGraph's Postgres checkpoint tables."""
    __tablename__ = "agent_workflows"
    thread_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    workflow_type: Mapped[str] = mapped_column(String(30), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(15), nullable=False)  # RUNNING | INTERRUPTED | COMPLETED | FAILED
    last_node: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[dt.datetime] = now_col()
    updated_at: Mapped[dt.datetime] = now_col()
    resumed_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class KbChunk(Base):
    """Knowledge-base chunks searched with PostgreSQL full-text search (see docs: why not pgvector)."""
    __tablename__ = "kb_chunks"
    __table_args__ = (UniqueConstraint("source", "section", name="uq_kb_chunks_source_section"),
                      Index("ix_kb_chunks_tsv", "tsv", postgresql_using="gin"))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(120), nullable=False)
    section: Mapped[str] = mapped_column(String(160), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    tsv: Mapped[Any] = mapped_column(TSVECTOR, Computed("to_tsvector('english', section || ' ' || content)", persisted=True))
    updated_at: Mapped[dt.datetime] = now_col()


class JobLock(Base):
    __tablename__ = "job_locks"
    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    owner: Mapped[str] = mapped_column(String(80), nullable=False)
    locked_until: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
