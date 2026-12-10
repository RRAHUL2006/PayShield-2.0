"""Refunds: partial and multiple, concurrency-safe, human-approved, and safe under provider timeouts.

  request_refund  -> locks the payment row, checks (paid - reserved) with the C++ rule, reserves the amount, opens an approval
  approvals.decide-> a HUMAN approves/rejects (see approvals.py)
  execute_refund  -> three phases (claim / provider call / record) so no DB lock is held across the network call
  resolve_refund  -> settles refunds whose provider outcome was uncertain (lookup by refund key; replay only if idempotent)

A refund whose outcome is UNKNOWN keeps its amount reserved: an uncertain refund is never treated as "no money left".
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants import ApprovalKind, EventType, PaymentStatus, RefundStatus
from app.db import session_scope
from app.dispatch import get_dispatcher
from app.engine import get_engine
from app.logging_setup import log
from app.models import ApprovalRequest, Payment, Provider, Refund, RefundAttempt
from app.providers import ProviderLookupError, ProviderNotExecuted, ProviderRegistry, ProviderTimeout, get_registry
from app.services import approvals, events, payments, reconciliation
from app.services.audit import record_audit

logger = logging.getLogger("payshield.refunds")


class RefundRejected(Exception):
    """The request breaks a rule (over-refund, not refundable, ...). Carries a machine-readable code."""
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


class RefundIdempotencyConflict(Exception):
    pass


def reserved_paise(session: Session, payment_id: str) -> int:
    return int(session.scalar(select(func.coalesce(func.sum(Refund.amount_paise), 0)).where(
        Refund.payment_id == payment_id, Refund.status.in_(RefundStatus.RESERVING))))


def request_refund(session: Session, payment_id: str, amount_paise: int, *, reason: str, requested_by: str,
                   idempotency_key: str | None = None, workflow_thread_id: str | None = None) -> tuple[Refund, ApprovalRequest, bool]:
    """Returns (refund, approval, replayed). The payment row lock serialises concurrent requests for one payment, so two
    simultaneous refunds can never together exceed the paid amount."""
    fp = hashlib.sha256(f"{payment_id}|{amount_paise}|{reason}".encode()).hexdigest()
    if idempotency_key:
        existing = session.scalars(select(Refund).where(Refund.idempotency_key == idempotency_key)).first()
        if existing:
            if existing.request_fingerprint != fp:
                raise RefundIdempotencyConflict("idempotency key was used with a different refund request")
            ap = session.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == existing.approval_request_id)).first()
            return existing, ap, True
    if amount_paise <= 0:
        raise RefundRejected("INVALID_AMOUNT", "refund amount must be positive")
    p = payments.lock_payment(session, payment_id)
    if p.status not in PaymentStatus.REFUNDABLE:
        raise RefundRejected("PAYMENT_NOT_REFUNDABLE", f"payment is {p.status}; only captured payments can be refunded")
    check = get_engine().refund_check(p.amount_paise, reserved_paise(session, payment_id), amount_paise)
    if not check["ok"]:
        raise RefundRejected(check.get("code") or "REFUND_EXCEEDS_REMAINING", check.get("message") or "refund exceeds the remaining refundable amount")
    refund = Refund(refund_id="REF-" + uuid.uuid4().hex[:12].upper(), payment_id=payment_id, amount_paise=amount_paise,
                    status=RefundStatus.PENDING_APPROVAL, reason=reason[:300], requested_by=requested_by,
                    idempotency_key=idempotency_key, request_fingerprint=fp, workflow_thread_id=workflow_thread_id)
    session.add(refund)
    session.flush()
    ap = approvals.create_request(session, kind=ApprovalKind.REFUND, entity_type="refund", entity_id=refund.refund_id,
                                  params={"payment_id": payment_id, "refund_id": refund.refund_id, "amount_paise": amount_paise},
                                  amount_paise=amount_paise, requested_by=requested_by, scope=f"refund:{payment_id}",
                                  workflow_thread_id=workflow_thread_id)
    refund.approval_request_id = ap.request_id
    events.emit(session, EventType.REFUND_REQUESTED, "refund", refund.refund_id,
                {"refund_id": refund.refund_id, "payment_id": payment_id, "amount_paise": amount_paise, "approval_request_id": ap.request_id},
                dedupe_key=f"refund-requested:{refund.refund_id}")
    record_audit(session, "REFUND_REQUESTED", "refund", refund.refund_id, {"payment_id": payment_id, "amount_paise": amount_paise, "reason": reason}, actor=requested_by)
    return refund, ap, False


@dataclasses.dataclass
class _Plan:
    refund_id: str
    payment_id: str
    provider_id: str
    amount_paise: int
    attempt_id: int
    attempt_number: int
    scenario: str | None


def _prepare(refund_id: str) -> _Plan | None:
    with session_scope() as s:
        r = s.scalars(select(Refund).where(Refund.refund_id == refund_id).with_for_update()).first()
        if r is None or r.status != RefundStatus.APPROVED:
            return None                                              # not approved, or another worker already took it
        ap = s.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == r.approval_request_id).with_for_update()).first()
        approvals.assert_executable(ap, {"payment_id": r.payment_id, "refund_id": r.refund_id, "amount_paise": r.amount_paise})
        p = payments.lock_payment(s, r.payment_id)
        if p.status not in PaymentStatus.REFUNDABLE or not p.provider_id:
            r.status, r.failure_reason = RefundStatus.FAILED, f"payment is {p.status}; cannot refund"
            ap.execution_status = "FAILED"
            return None
        if p.status != PaymentStatus.REFUND_PENDING:
            payments.change_status(s, p, PaymentStatus.REFUND_PENDING, data={"refund_id": r.refund_id, "amount_paise": r.amount_paise})
        r.status, ap.execution_status = RefundStatus.EXECUTING, "EXECUTING"
        n = int(s.scalar(select(func.count()).select_from(RefundAttempt).where(RefundAttempt.refund_id == refund_id))) + 1
        att = RefundAttempt(refund_id=refund_id, attempt_number=n, provider_id=p.provider_id, status="STARTED")
        s.add(att)
        s.flush()
        return _Plan(r.refund_id, r.payment_id, p.provider_id, r.amount_paise, att.id, n, p.sandbox_scenario if (p.sandbox_scenario or "").startswith("REFUND_") else None)


def _provider_caps(provider_id: str) -> tuple[bool, bool]:
    with session_scope() as s:
        pr = s.get(Provider, provider_id)
        return bool(pr.idempotent_execution), bool(pr.authoritative_lookup)


def _call_provider(plan: _Plan, registry: ProviderRegistry, *, first_attempt_of_scenario: bool = True) -> tuple[str, str | None, str | None]:
    """Returns (outcome, provider_reference, error); outcome in SUCCESS | FAILED | UNKNOWN."""
    adapter = registry.get(plan.provider_id)
    try:
        res = adapter.refund(refund_key=plan.refund_id, payment_id=plan.payment_id, amount_paise=plan.amount_paise, scenario=plan.scenario)
        return ("SUCCESS" if res.status == "SUCCESS" else "FAILED"), res.provider_refund_reference, res.failure_code
    except ProviderNotExecuted as exc:
        return "FAILED", None, exc.code
    except ProviderTimeout:
        pass
    # timeout: the refund may or may not have happened -> ask the provider before deciding anything
    try:
        found = adapter.lookup_refund(plan.refund_id)
    except ProviderLookupError:
        return "UNKNOWN", None, "provider timeout and status lookup unavailable"
    if found is not None:
        return ("SUCCESS" if found.status == "SUCCESS" else "FAILED"), found.provider_refund_reference, found.failure_code
    idempotent, authoritative = _provider_caps(plan.provider_id)
    if idempotent:                                  # same refund_key => the provider executes at most once, so replay is safe
        try:
            res = adapter.refund(refund_key=plan.refund_id, payment_id=plan.payment_id, amount_paise=plan.amount_paise, scenario=plan.scenario)
            return ("SUCCESS" if res.status == "SUCCESS" else "FAILED"), res.provider_refund_reference, res.failure_code
        except (ProviderTimeout, ProviderNotExecuted):
            return "UNKNOWN", None, "replay with the same refund key also failed"
    return "UNKNOWN", None, "no provider record and replay is not safe for this provider"


def _record(plan: _Plan, outcome: str, reference: str | None, error: str | None) -> str:
    with session_scope() as s:
        r = s.scalars(select(Refund).where(Refund.refund_id == plan.refund_id).with_for_update()).first()
        ap = s.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == r.approval_request_id).with_for_update()).first()
        p = payments.lock_payment(s, plan.payment_id)
        att = s.get(RefundAttempt, plan.attempt_id)
        att.status, att.provider_reference, att.error, att.finished_at = {"SUCCESS": "SUCCEEDED"}.get(outcome, outcome), reference, error, events.utcnow()
        r.updated_at = events.utcnow()
        if outcome == "SUCCESS":
            r.status, r.provider_refund_reference, r.completed_at, ap.execution_status, ap.executed_at = \
                RefundStatus.COMPLETED, reference, events.utcnow(), "EXECUTED", events.utcnow()
            p.refunded_paise += r.amount_paise
            target = get_engine().status_after_refund(p.amount_paise, p.refunded_paise)
            if p.status == PaymentStatus.REFUND_PENDING or (p.status == PaymentStatus.PARTIALLY_REFUNDED and target == PaymentStatus.REFUNDED):
                payments.change_status(s, p, target, data={"refund_id": r.refund_id, "refunded_paise": p.refunded_paise})
            events.emit(s, EventType.REFUND_COMPLETED, "refund", r.refund_id,
                        {"refund_id": r.refund_id, "payment_id": r.payment_id, "amount_paise": r.amount_paise, "refunded_total_paise": p.refunded_paise},
                        dedupe_key=f"refund-completed:{r.refund_id}")
            record_audit(s, "REFUND_COMPLETED", "refund", r.refund_id, {"payment_id": r.payment_id, "amount_paise": r.amount_paise}, actor="refund-executor")
        elif outcome == "FAILED":
            r.status, r.failure_reason, ap.execution_status = RefundStatus.FAILED, error or "provider declined", "FAILED"
            _restore_payment_status(s, p, r.refund_id)
            events.emit(s, EventType.REFUND_FAILED, "refund", r.refund_id,
                        {"refund_id": r.refund_id, "payment_id": r.payment_id, "amount_paise": r.amount_paise, "reason": error},
                        dedupe_key=f"refund-failed:{r.refund_id}")
            record_audit(s, "REFUND_FAILED", "refund", r.refund_id, {"reason": error}, actor="refund-executor")
        else:                                                    # UNKNOWN: amount stays reserved; open a case for a human/agent
            r.status, r.failure_reason = RefundStatus.UNKNOWN, error
            reconciliation.open_case(s, payment=p, case_type="UNCERTAIN_REFUND", provider_id=plan.provider_id,
                                     provider_snapshot={"refund_id": r.refund_id, "amount_paise": r.amount_paise},
                                     note=f"Refund {r.refund_id}: provider outcome unknown ({error}).")
            record_audit(s, "REFUND_OUTCOME_UNKNOWN", "refund", r.refund_id, {"reason": error}, actor="refund-executor")
        return r.status


def _restore_payment_status(s: Session, p: Payment, refund_id: str) -> None:
    if p.status != PaymentStatus.REFUND_PENDING:
        return
    still_running = s.scalar(select(func.count()).select_from(Refund).where(
        Refund.payment_id == p.payment_id, Refund.status.in_((RefundStatus.EXECUTING, RefundStatus.UNKNOWN)), Refund.refund_id != refund_id))
    if still_running:
        return
    payments.change_status(s, p, PaymentStatus.PARTIALLY_REFUNDED if p.refunded_paise > 0 else PaymentStatus.SUCCEEDED,
                           data={"refund_id": refund_id, "reason": "refund did not complete"})


def execute_refund(refund_id: str, registry: ProviderRegistry | None = None) -> str | None:
    plan = _prepare(refund_id)
    if plan is None:
        with session_scope() as s:
            r = s.scalars(select(Refund).where(Refund.refund_id == refund_id)).first()
            return r.status if r else None
    outcome, ref, err = _call_provider(plan, registry or get_registry())
    status = _record(plan, outcome, ref, err)
    log(logger, logging.INFO, "refund executed", refund_id=refund_id, outcome=outcome, status=status)
    get_dispatcher().relay_outbox()
    return status


def resolve_refund(refund_id: str, registry: ProviderRegistry | None = None) -> str | None:
    """Settle an UNKNOWN refund: ask the provider; replay with the same key only when the provider is idempotent."""
    registry = registry or get_registry()
    with session_scope() as s:
        r = s.scalars(select(Refund).where(Refund.refund_id == refund_id)).first()
        if r is None or r.status != RefundStatus.UNKNOWN:
            return r.status if r else None
        p = payments.get_payment(s, r.payment_id)
        n = int(s.scalar(select(func.count()).select_from(RefundAttempt).where(RefundAttempt.refund_id == refund_id))) + 1
        att = RefundAttempt(refund_id=refund_id, attempt_number=n, provider_id=p.provider_id, status="STARTED")
        s.add(att)
        s.flush()
        plan = _Plan(r.refund_id, r.payment_id, p.provider_id, r.amount_paise, att.id, n, None)
    outcome, ref, err = _call_provider(plan, registry)
    if outcome == "UNKNOWN":
        with session_scope() as s:
            s.get(RefundAttempt, plan.attempt_id).status = "UNKNOWN"
        return RefundStatus.UNKNOWN
    status = _record(plan, outcome, ref, err)
    with session_scope() as s:                                       # close the case this uncertainty opened
        from app.models import ReconciliationCase
        for c in s.scalars(select(ReconciliationCase).where(ReconciliationCase.payment_id == plan.payment_id,
                                                            ReconciliationCase.case_type == "UNCERTAIN_REFUND",
                                                            ReconciliationCase.status.in_(["OPEN", "ESCALATED"])).with_for_update()):
            reconciliation._close(s, c, "AUTO_RESOLVED", f"Provider confirmed refund {refund_id} as {outcome}.", "refund-executor", {"refund_id": refund_id})
    return status


def dispatch_approved(refund_id: str) -> None:
    """Called after the approval transaction has COMMITTED, so the worker is guaranteed to see APPROVED."""
    get_dispatcher().execute_refund(refund_id)
