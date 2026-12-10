"""v1 baseline: every table the PayShield v1 code created (schema.sql + ensure_phase1..4 at startup).

Idempotent (IF NOT EXISTS) so it can be applied to a fresh database *or* adopted by an existing v1 database
without touching its data. It also creates the `traffic_simulation_runs` table that v1's live code forgot.

Revision ID: 0001
Revises:
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS payments (
        id BIGSERIAL PRIMARY KEY, payment_id VARCHAR(40) NOT NULL UNIQUE, idempotency_key VARCHAR(128) NOT NULL UNIQUE,
        request_fingerprint VARCHAR(64) NOT NULL, customer_name VARCHAR(120) NOT NULL, customer_email VARCHAR(254) NOT NULL,
        amount_paise BIGINT NOT NULL CHECK (amount_paise > 0), currency CHAR(3) NOT NULL DEFAULT 'INR',
        method VARCHAR(30) NOT NULL,
        status VARCHAR(20) NOT NULL CHECK (status IN ('PENDING','SUCCESS','FAILED','REFUNDED')),
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS idx_payments_created_at ON payments(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status)",
    """CREATE TABLE IF NOT EXISTS refunds (
        id BIGSERIAL PRIMARY KEY, refund_id VARCHAR(40) NOT NULL UNIQUE,
        payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
        amount_paise BIGINT NOT NULL CHECK (amount_paise > 0), status VARCHAR(20) NOT NULL DEFAULT 'SUCCESS',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS payment_events (
        id BIGSERIAL PRIMARY KEY, payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
        event_type VARCHAR(60) NOT NULL, previous_status VARCHAR(20), new_status VARCHAR(20),
        event_data JSONB NOT NULL DEFAULT '{}'::jsonb, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS idx_payment_events_payment_created ON payment_events(payment_id, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS failure_reasons (
        id BIGSERIAL PRIMARY KEY, payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
        failure_code VARCHAR(80) NOT NULL, category VARCHAR(60) NOT NULL, description TEXT NOT NULL,
        retryable BOOLEAN NOT NULL DEFAULT FALSE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS idx_failure_reasons_category ON failure_reasons(category)",
    """CREATE TABLE IF NOT EXISTS retry_attempts (
        id BIGSERIAL PRIMARY KEY, payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
        attempt_number INTEGER NOT NULL, idempotency_key VARCHAR(128) NOT NULL, status VARCHAR(20) NOT NULL DEFAULT 'SCHEDULED',
        failure_code VARCHAR(80), created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE(payment_id, idempotency_key), UNIQUE(payment_id, attempt_number))""",
    "CREATE INDEX IF NOT EXISTS idx_retry_attempts_payment ON retry_attempts(payment_id, created_at DESC)",
    """CREATE TABLE IF NOT EXISTS webhook_endpoints (
        id BIGSERIAL PRIMARY KEY, url TEXT NOT NULL, description VARCHAR(120) NOT NULL DEFAULT '',
        secret VARCHAR(128) NOT NULL, enabled BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS webhook_deliveries (
        id BIGSERIAL PRIMARY KEY, endpoint_id BIGINT NOT NULL REFERENCES webhook_endpoints(id),
        event_type VARCHAR(80) NOT NULL, payload JSONB NOT NULL, status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
        attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_http_status INTEGER, last_error TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), delivered_at TIMESTAMPTZ)""",
    "CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_due ON webhook_deliveries(status, next_attempt_at)",
    """CREATE TABLE IF NOT EXISTS reconciliation_runs (
        id BIGSERIAL PRIMARY KEY, filename VARCHAR(255) NOT NULL DEFAULT 'provider-statement.csv',
        total_rows INTEGER NOT NULL DEFAULT 0, matched_rows INTEGER NOT NULL DEFAULT 0, missing_rows INTEGER NOT NULL DEFAULT 0,
        mismatch_rows INTEGER NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    """CREATE TABLE IF NOT EXISTS reconciliation_items (
        id BIGSERIAL PRIMARY KEY, run_id BIGINT NOT NULL REFERENCES reconciliation_runs(id) ON DELETE CASCADE,
        payment_id VARCHAR(40), provider_reference VARCHAR(100), internal_amount_paise BIGINT, provider_amount_paise BIGINT,
        internal_status VARCHAR(20), provider_status VARCHAR(20), result VARCHAR(30) NOT NULL, details TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS idx_recon_items_run ON reconciliation_items(run_id, result)",
    """CREATE TABLE IF NOT EXISTS audit_logs (
        id BIGSERIAL PRIMARY KEY, actor VARCHAR(120) NOT NULL DEFAULT 'merchant-admin', action VARCHAR(100) NOT NULL,
        entity_type VARCHAR(60) NOT NULL, entity_id VARCHAR(120), details JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at DESC)",
    """CREATE TABLE IF NOT EXISTS risk_assessments (
        id BIGSERIAL PRIMARY KEY, payment_id VARCHAR(40) NOT NULL REFERENCES payments(payment_id),
        score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100), level VARCHAR(20) NOT NULL,
        reasons JSONB NOT NULL DEFAULT '[]'::jsonb, assessed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE(payment_id))""",
    """CREATE TABLE IF NOT EXISTS traffic_simulation_runs (
        id BIGSERIAL PRIMARY KEY, requested_count INTEGER NOT NULL, completed_count INTEGER NOT NULL DEFAULT 0,
        successful_count INTEGER NOT NULL DEFAULT 0, failed_count INTEGER NOT NULL DEFAULT 0, amount_paise BIGINT NOT NULL,
        success_rate_target NUMERIC(5,2) NOT NULL, routing_strategy VARCHAR(30) NOT NULL,
        results JSONB NOT NULL DEFAULT '[]'::jsonb, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
    "CREATE INDEX IF NOT EXISTS idx_traffic_simulation_runs_created ON traffic_simulation_runs(created_at DESC)",
]


def upgrade() -> None:
    for stmt in STATEMENTS:
        op.execute(stmt)


def downgrade() -> None:
    raise RuntimeError("The v1 baseline is not reversible (it would drop customer payment data).")
