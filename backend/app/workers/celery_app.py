"""Celery application. Reliability settings matter more than throughput here:

* acks_late + reject_on_worker_lost  -> a task whose worker dies is re-delivered (all tasks are idempotent)
* prefetch 1                         -> a slow payment never hides queued work behind it
* visibility_timeout > max countdown -> delayed retries are not re-delivered early by the Redis broker
* SIGTERM = warm shutdown            -> running tasks finish before the container stops (compose gives 60s)
"""
from __future__ import annotations

from celery import Celery
from celery.schedules import crontab
from celery.signals import worker_process_init

from app.config import get_settings

cfg = get_settings()
celery = Celery("payshield", broker=cfg.redis_url, include=["app.workers.tasks"])
celery.conf.update(
    task_default_queue="payshield", task_acks_late=True, task_reject_on_worker_lost=True, worker_prefetch_multiplier=1,
    task_serializer="json", accept_content=["json"], result_backend=None, task_ignore_result=True,
    broker_transport_options={"visibility_timeout": 3600}, broker_connection_retry_on_startup=True,
    task_time_limit=120, task_soft_time_limit=90, timezone="UTC", enable_utc=True, worker_send_task_events=True,
    task_always_eager=cfg.celery_eager, task_eager_propagates=True,
    beat_schedule={
        "relay-outbox": {"task": "payshield.relay_outbox", "schedule": 5.0},
        "deliver-webhooks": {"task": "payshield.process_due_webhooks", "schedule": 5.0},
        "recover-stale-payments": {"task": "payshield.recover_stale", "schedule": 60.0},
        "expire-approvals": {"task": "payshield.expire_approvals", "schedule": 60.0},
        "resolve-unknown-refunds": {"task": "payshield.resolve_unknown_refunds", "schedule": 120.0},
        "reconcile-providers": {"task": "payshield.reconcile_all_providers", "schedule": crontab(minute=7)},   # hourly
        "assess-risk": {"task": "payshield.assess_risk", "schedule": crontab(minute="*/15")},
    },
)
celery.conf.beat_schedule_filename = "/tmp/celerybeat-schedule"      # writable in a read-only container


@worker_process_init.connect
def _init_worker(**_):
    from app.logging_setup import configure_logging
    from app.services import events
    configure_logging()
    events.register_default_consumers()
