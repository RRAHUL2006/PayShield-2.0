"""Test harness: real PostgreSQL (fresh database migrated with Alembic), real Redis, the real C++ engine binary."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
ADMIN_URL = os.getenv("TEST_DATABASE_ADMIN_URL", "postgresql://payshield:payshield_dev_password@localhost:5432/postgres")
TEST_DB = f"payshield_test_{uuid.uuid4().hex[:8]}"


def _build_engine() -> str:
    explicit = os.getenv("PAYMENT_CORE_BIN")
    if explicit and Path(explicit).exists():
        return explicit
    build = Path(os.getenv("PAYSHIELD_CPP_BUILD", "/tmp/payshield_cpp_build"))
    subprocess.run(["cmake", "-S", str(ROOT / "cpp-engine"), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release"], check=True, capture_output=True)
    subprocess.run(["cmake", "--build", str(build)], check=True, capture_output=True)
    return str(build / "payment-core")


def pytest_configure(config):
    import psycopg
    base = ADMIN_URL.rsplit("/", 1)[0]
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{TEST_DB}"')
    os.environ.update({
        "DATABASE_URL": f"{base}/{TEST_DB}", "PAYMENT_CORE_BIN": _build_engine(),
        "REDIS_URL": os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15"), "PAYSHIELD_ENV": "test",
        "JWT_SECRET": "test-secret-test-secret-test-secret-123456", "RATE_LIMIT_PER_MINUTE": "100000",
        "AUTH_RATE_LIMIT_PER_MINUTE": "100000", "SANDBOX_MODE": "true", "ALLOW_PRIVATE_WEBHOOKS": "true",
        "RETRY_BASE_SECONDS": "1", "RETRY_MAX_SECONDS": "4", "MAX_RETRIES": "3", "CIRCUIT_FAILURE_THRESHOLD": "3",
        "CIRCUIT_COOLDOWN_SECONDS": "30", "STALE_PAYMENT_SECONDS": "60", "UNKNOWN_RESOLUTION_MAX_ATTEMPTS": "3",
        "PROVIDER_TIMEOUT_SECONDS": "1.0", "WEBHOOK_MAX_ATTEMPTS": "3", "OUTBOX_MAX_ATTEMPTS": "3",
        "INLINE_PROCESSING": "false", "BCRYPT_ROUNDS": "4", "ANTHROPIC_API_KEY": "", "LANGSMITH_TRACING": "false"})
    from alembic import command
    from alembic.config import Config
    cfg = Config(str(ROOT / "backend" / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "backend" / "alembic"))
    command.upgrade(cfg, "head")


def pytest_unconfigure(config):
    import psycopg
    try:
        from app.db import dispose_engine
        dispose_engine()
    except Exception:
        pass
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')


@pytest.fixture(autouse=True)
def clean_state():
    from sqlalchemy import text
    from app.db import get_engine, session_scope
    from app import dispatch, engine as core_engine, providers
    from app.config import reset_settings_cache
    from app.services import events, reference_data
    reset_settings_cache()
    core_engine.reset_engine()
    with get_engine().begin() as conn:
        tables = [r[0] for r in conn.execute(text("select tablename from pg_tables where schemaname='public' and tablename not in ('alembic_version')"))]
        conn.execute(text("TRUNCATE " + ",".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE"))
    with session_scope() as s:
        reference_data.seed_reference_data(s)
    try:
        from redis import Redis
        Redis.from_url(os.environ["REDIS_URL"]).flushdb()
    except Exception:
        pass
    events._CONSUMERS.clear()
    events.register_default_consumers()
    dispatch.set_dispatcher(dispatch.RecordingDispatcher())
    providers.set_registry(None)
    yield
    dispatch.set_dispatcher(None)
    providers.set_registry(None)


@pytest.fixture
def sims():
    """Three in-process simulated providers wired into the registry (deterministic seeds)."""
    from app.provider_sim_core import SimProvider
    from app.providers import InProcessAdapter, ProviderRegistry, set_registry
    s = {"alpha": SimProvider("alpha", "Provider Alpha", 98, 250, 150, seed=1),
         "beta": SimProvider("beta", "Provider Beta", 95, 120, 110, seed=2),
         "gamma": SimProvider("gamma", "Provider Gamma", 90, 180, 80, seed=3)}
    for sim in s.values():
        sim.success_rate = 100.0          # outcomes come only from explicit scenarios/faults, never from chance
    set_registry(ProviderRegistry({k: InProcessAdapter(v) for k, v in s.items()}))
    return s


@pytest.fixture
def recorder():
    from app import dispatch
    return dispatch.get_dispatcher()


@pytest.fixture
def inline():
    """Run follow-up work (retries, resolutions, outbox relay) synchronously."""
    from app import dispatch
    dispatch.set_dispatcher(dispatch.InlineDispatcher())


def make_payment(amount=10_000, method="UPI", currency="INR", scenario=None, key=None, strategy=None, email="cust@example.com"):
    from app.db import session_scope
    from app.services import payments
    with session_scope() as s:
        p, replayed = payments.create_payment(s, customer_name="Test Customer", customer_email=email, amount_paise=amount,
                                              currency=currency, method=method, idempotency_key=key or uuid.uuid4().hex,
                                              sandbox_scenario=scenario, strategy=strategy)
        return p.payment_id


def load(payment_id):
    from app.db import session_scope
    from app.services import payments
    with session_scope() as s:
        p = payments.get_payment(s, payment_id)
        s.expunge(p)
        return p


@pytest.fixture
def helpers():
    class H:
        make_payment = staticmethod(make_payment)
        load = staticmethod(load)
    return H
