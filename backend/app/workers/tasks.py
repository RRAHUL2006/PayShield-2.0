"""Celery tasks. Every task is idempotent (re-delivery after a crash is safe) and thin: business rules live in services/."""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from app.db import session_scope
from app.logging_setup import log
from app.models import Provider, Refund
from app.services import approvals, events, locks, orchestrator, reconciliation, refunds, risk, webhooks
from app.workers.celery_app import celery

logger = logging.getLogger("payshield.tasks")
TRANSIENT = dict(autoretry_for=(OperationalError,), retry_backoff=2, retry_backoff_max=60, retry_jitter=True, max_retries=5)


@celery.task(name="payshield.process_payment", **TRANSIENT)
def process_payment(payment_id: str) -> str:
    return orchestrator.process_payment(payment_id)


@celery.task(name="payshield.resolve_unknown_outcome", **TRANSIENT)
def resolve_unknown_outcome(payment_id: str) -> str:
    return orchestrator.resolve_unknown(payment_id)


@celery.task(name="payshield.execute_refund", **TRANSIENT)
def execute_refund(refund_id: str) -> str | None:
    return refunds.execute_refund(refund_id)


@celery.task(name="payshield.relay_outbox")
def relay_outbox() -> dict:
    with locks.job_lock("relay-outbox", ttl_seconds=30) as got:
        if not got:
            return {"skipped": True}
        total = {"claimed": 0, "published": 0, "retried": 0, "dead": 0}
        for _ in range(10):                                     # drain a bounded amount per tick
            stats = events.relay_batch(batch_size=100)
            for k in total:
                total[k] += stats.get(k, 0)
            if stats["claimed"] < 100:
                break
        if total["published"]:
            from app.dispatch import get_dispatcher
            get_dispatcher().deliver_webhooks()
        return total


@celery.task(name="payshield.process_due_webhooks")
def process_due_webhooks() -> dict:
    return webhooks.process_due()                              # row-level leases make concurrent workers safe


@celery.task(name="payshield.recover_stale")
def recover_stale() -> dict:
    with locks.job_lock("recover-stale", ttl_seconds=120) as got:
        return orchestrator.recover_stale() if got else {"skipped": True}


@celery.task(name="payshield.expire_approvals")
def expire_approvals() -> int:
    with locks.job_lock("expire-approvals", ttl_seconds=60) as got:
        if not got:
            return 0
        with session_scope() as s:
            return approvals.expire_due(s)


@celery.task(name="payshield.resolve_unknown_refunds")
def resolve_unknown_refunds() -> int:
    with locks.job_lock("resolve-unknown-refunds", ttl_seconds=110) as got:
        if not got:
            return 0
        with session_scope() as s:
            ids = list(s.scalars(select(Refund.refund_id).where(Refund.status == "UNKNOWN").limit(50)))
        for rid in ids:
            refunds.resolve_refund(rid)
        return len(ids)


@celery.task(name="payshield.reconcile_all_providers")
def reconcile_all_providers() -> dict:
    with session_scope() as s:
        providers = list(s.scalars(select(Provider.provider_id).where(Provider.enabled.is_(True))))
    return {pid: reconciliation.run_reconciliation(pid, trigger="SCHEDULED").get("status", "SKIPPED") for pid in providers}


@celery.task(name="payshield.assess_risk")
def assess_risk() -> int:
    with locks.job_lock("assess-risk", ttl_seconds=300) as got:
        if not got:
            return 0
        with session_scope() as s:
            return risk.assess_recent(s, actor="scheduler")
