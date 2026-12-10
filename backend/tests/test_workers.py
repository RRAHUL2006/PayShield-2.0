"""Celery wiring: task names match the dispatcher, beat tasks exist, and a REAL worker executes a payment end-to-end."""
import os
import subprocess
import sys
import time

import pytest

from app.workers.celery_app import celery
import app.workers.tasks  # noqa: F401  (registers the tasks, as a worker does via `include`)
from tests.conftest import load, make_payment

NAMES = {"payshield.process_payment", "payshield.resolve_unknown_outcome", "payshield.execute_refund", "payshield.relay_outbox",
         "payshield.process_due_webhooks", "payshield.recover_stale", "payshield.expire_approvals", "payshield.resolve_unknown_refunds",
         "payshield.reconcile_all_providers", "payshield.assess_risk"}


def test_every_dispatcher_and_beat_task_is_registered():
    registered = set(celery.tasks.keys())
    assert NAMES <= registered
    for entry in celery.conf.beat_schedule.values():
        assert entry["task"] in registered
    import inspect
    from app import dispatch
    sent = set(__import__("re").findall(r'_send\("(payshield\.[a-z_]+)"', inspect.getsource(dispatch)))
    assert len(sent) == 5 and sent <= registered


def test_reliability_settings():
    c = celery.conf
    assert c.task_acks_late and c.task_reject_on_worker_lost and c.worker_prefetch_multiplier == 1
    assert c.broker_transport_options["visibility_timeout"] > 300


def test_periodic_tasks_skip_when_lock_is_held():
    from app.services import locks
    from app.workers import tasks
    assert locks.acquire("recover-stale", 60, owner="someone-else")
    assert tasks.recover_stale.run() == {"skipped": True}
    locks.release("recover-stale", "someone-else")
    assert "redispatched" in tasks.recover_stale.run()


def test_expire_and_assess_tasks_run():
    from app.workers import tasks
    make_payment()
    assert tasks.expire_approvals.run() == 0
    assert tasks.assess_risk.run() == 1


@pytest.mark.skipif(os.getenv("SKIP_WORKER_E2E") == "1", reason="worker e2e disabled")
def test_real_worker_process_executes_a_payment_via_redis():
    """Starts real provider-simulator processes AND a real `celery worker`, sends the task through Redis, checks the DB."""
    import socket
    from sqlalchemy import text
    from app import providers
    from app.db import session_scope
    procs, ports = [], {}
    env = {**os.environ, "PYTHONPATH": os.getcwd()}
    try:
        for pid in ("alpha", "beta", "gamma"):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            ports[pid] = sock.getsockname()[1]
            sock.close()
            procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.provider_simulator:app", "--port", str(ports[pid]), "--log-level", "error"],
                                          env={**env, "PROVIDER_ID": pid, "SUCCESS_RATE": "100", "BASE_LATENCY_MS": "20"}))
        time.sleep(2.5)
        with session_scope() as s:
            for pid, port in ports.items():
                s.execute(text("UPDATE providers SET base_url=:u WHERE provider_id=:p"), {"u": f"http://127.0.0.1:{port}", "p": pid})
        providers.set_registry(None)
        pid = make_payment()
        worker = subprocess.Popen([sys.executable, "-m", "celery", "-A", "app.workers.celery_app", "worker", "-Q", "payshield", "-c", "1",
                                   "--loglevel", "WARNING", "-n", "e2e@%h"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        procs.append(worker)
        time.sleep(5)
        celery.send_task("payshield.process_payment", args=[pid])
        deadline = time.time() + 30
        while time.time() < deadline and load(pid).status not in ("SUCCEEDED", "FAILED"):
            time.sleep(0.5)
        assert load(pid).status == "SUCCEEDED", worker.stdout.read1(4000).decode() if worker.poll() is not None else "worker still running"
        assert load(pid).provider_reference
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                p.kill()
