"""Task dispatch abstraction so orchestration code is independent of Celery.

* CeleryDispatcher  – production: enqueue on Redis.
* InlineDispatcher  – INLINE_PROCESSING=true / simulator / tests: run synchronously (countdowns ignored).
* RecordingDispatcher – unit tests: record the calls without running anything.
If the broker is down the payment simply stays VALIDATED/PENDING and the monitor task re-dispatches it later.
"""
from __future__ import annotations

import logging

from app.config import get_settings
from app.logging_setup import log

logger = logging.getLogger("payshield.dispatch")


class Dispatcher:
    def process(self, payment_id: str, countdown: float = 0) -> None: ...
    def resolve(self, payment_id: str, countdown: float = 0) -> None: ...
    def execute_refund(self, refund_id: str) -> None: ...
    def relay_outbox(self) -> None: ...
    def deliver_webhooks(self) -> None: ...


class CeleryDispatcher(Dispatcher):
    def _send(self, name: str, args: list, countdown: float = 0) -> None:
        try:
            from app.workers.celery_app import celery
            celery.send_task(name, args=args, countdown=max(countdown, 0))
        except Exception as exc:  # noqa: BLE001 - broker outage must not fail the API call
            log(logger, logging.WARNING, "dispatch failed; monitor will re-drive", task=name, error=str(exc)[:200])

    def process(self, payment_id, countdown=0): self._send("payshield.process_payment", [payment_id], countdown)
    def resolve(self, payment_id, countdown=0): self._send("payshield.resolve_unknown_outcome", [payment_id], countdown)
    def execute_refund(self, refund_id): self._send("payshield.execute_refund", [refund_id])
    def relay_outbox(self): self._send("payshield.relay_outbox", [])
    def deliver_webhooks(self): self._send("payshield.process_due_webhooks", [])


class InlineDispatcher(Dispatcher):
    def process(self, payment_id, countdown=0):
        from app.services import orchestrator
        orchestrator.process_payment(payment_id, force=True)

    def resolve(self, payment_id, countdown=0):
        from app.services import orchestrator
        orchestrator.resolve_unknown(payment_id, force=True)

    def execute_refund(self, refund_id):
        from app.services import refunds
        refunds.execute_refund(refund_id)

    def relay_outbox(self):
        from app.services import events
        events.relay_batch()

    def deliver_webhooks(self):
        pass


class RecordingDispatcher(Dispatcher):
    def __init__(self):
        self.calls: list[tuple] = []

    def process(self, payment_id, countdown=0): self.calls.append(("process", payment_id, countdown))
    def resolve(self, payment_id, countdown=0): self.calls.append(("resolve", payment_id, countdown))
    def execute_refund(self, refund_id): self.calls.append(("execute_refund", refund_id))
    def relay_outbox(self): self.calls.append(("relay_outbox",))
    def deliver_webhooks(self): self.calls.append(("deliver_webhooks",))


_dispatcher: Dispatcher | None = None


def get_dispatcher() -> Dispatcher:
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = InlineDispatcher() if get_settings().inline_processing else CeleryDispatcher()
    return _dispatcher


def set_dispatcher(d: Dispatcher | None) -> None:
    global _dispatcher
    _dispatcher = d
