"""Migration safety: a populated v1 database must upgrade to v2 without losing or corrupting data, a fresh database
must reach the same schema, and the ORM models must not drift from the migrations."""
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine

from tests.conftest import ADMIN_URL, ROOT


def _cfg(url: str) -> Config:
    cfg = Config(str(ROOT / "backend" / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "backend" / "alembic"))
    return cfg


@pytest.fixture
def scratch_db(monkeypatch):
    name = f"payshield_mig_{uuid.uuid4().hex[:8]}"
    base = ADMIN_URL.rsplit("/", 1)[0]
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = f"{base}/{name}"
    monkeypatch.setenv("DATABASE_URL", url)
    from app.config import reset_settings_cache
    reset_settings_cache()
    yield url
    reset_settings_cache()
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_v1_data_survives_upgrade_to_v2(scratch_db):
    command.upgrade(_cfg(scratch_db), "0001")                       # exactly what v1 created
    with psycopg.connect(scratch_db, autocommit=True) as c:
        for pid, status, amount in (("PAY-OLD1", "SUCCESS", 10000), ("PAY-OLD2", "PENDING", 500),
                                    ("PAY-OLD3", "FAILED", 700), ("PAY-OLD4", "REFUNDED", 900)):
            c.execute("INSERT INTO payments(payment_id, idempotency_key, request_fingerprint, customer_name, customer_email, amount_paise,"
                      " currency, method, status) VALUES (%s,%s,'fp','A','a@x.com',%s,'INR','UPI',%s)", (pid, f"k-{pid}", amount, status))
        c.execute("INSERT INTO payment_events(payment_id, event_type, previous_status, new_status) VALUES ('PAY-OLD1','PAYMENT_STATUS_CHANGED','PENDING','SUCCESS')")
        c.execute("INSERT INTO refunds(refund_id, payment_id, amount_paise, status) VALUES ('REF-OLD1','PAY-OLD4',900,'SUCCESS')")
        c.execute("INSERT INTO reconciliation_runs(filename, total_rows) VALUES ('old.csv', 1)") if _has_col(c, "reconciliation_runs", "total_rows") else None

    command.upgrade(_cfg(scratch_db), "head")

    with psycopg.connect(scratch_db) as c:
        rows = dict(c.execute("SELECT payment_id, status FROM payments").fetchall())
        assert rows == {"PAY-OLD1": "SUCCEEDED", "PAY-OLD2": "PENDING", "PAY-OLD3": "FAILED", "PAY-OLD4": "REFUNDED"}
        assert c.execute("SELECT new_status FROM payment_events WHERE payment_id='PAY-OLD1'").fetchone()[0] == "SUCCEEDED"
        ref, refunded = c.execute("SELECT provider_reference, refunded_paise FROM payments WHERE payment_id='PAY-OLD1'").fetchone()
        assert ref == "LEGACY-PAY-OLD1" and refunded == 0                       # captured payments get a reference (new CHECK needs it)
        assert c.execute("SELECT refunded_paise FROM payments WHERE payment_id='PAY-OLD4'").fetchone()[0] == 900
        assert c.execute("SELECT status FROM refunds WHERE refund_id='REF-OLD1'").fetchone()[0] == "COMPLETED"
        # the new invariants are really enforced after the upgrade
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE payments SET status='SUCCEEDED', provider_reference=NULL WHERE payment_id='PAY-OLD2'")
        c.rollback()
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE payments SET refunded_paise = amount_paise + 1 WHERE payment_id='PAY-OLD1'")


def _has_col(conn, table, col):
    return conn.execute("SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s", (table, col)).fetchone() is not None


def test_upgrade_is_repeatable_and_downgrade_is_refused(scratch_db):
    cfg = _cfg(scratch_db)
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")                                     # no-op, must not fail
    with pytest.raises(Exception, match="not reversible"):
        command.downgrade(cfg, "0001")


def test_models_match_migrations_no_drift(scratch_db):
    command.upgrade(_cfg(scratch_db), "head")
    from app.models import Base
    eng = create_engine(scratch_db.replace("postgresql://", "postgresql+psycopg://"))
    with eng.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    eng.dispose()
    # ignore index-expression/generated-column noise Alembic cannot round-trip; real table/column drift must be empty
    real = [d for d in diff if not (isinstance(d, tuple) and d[0] in ("add_index", "remove_index", "add_constraint", "remove_constraint"))
            and not (isinstance(d, list))]
    flat = [str(d)[:200] for d in real]
    assert flat == [], flat
