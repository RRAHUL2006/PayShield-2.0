"""Refunds: partial/multiple, concurrency-safe, human-approved, safe under provider timeouts."""
import datetime as dt
import threading

import pytest
from sqlalchemy import func, select

from app.constants import PaymentStatus as S, RefundStatus as R
from app.db import session_scope
from app.models import ApprovalRequest, AuditLog, OutboxEvent, Payment, ReconciliationCase, Refund
from app.services import approvals, orchestrator, refunds
from tests.conftest import load, make_payment


def paid(sims, amount=10_000, scenario=None):
    pid = make_payment(amount=amount, scenario=scenario)
    assert orchestrator.process_payment(pid, force=True) == S.SUCCEEDED
    return pid


def ask(pid, amount, by="op@x.com", key=None, reason="customer request"):
    with session_scope() as s:
        r, ap, replay = refunds.request_refund(s, pid, amount, reason=reason, requested_by=by, idempotency_key=key)
        return r.refund_id, ap.request_id


def approve(request_id, by="boss@x.com", role="APPROVER"):
    with session_scope() as s:
        approvals.decide(s, request_id, approve=True, reviewer_id=None, reviewer_email=by, reviewer_role=role)


def refund_row(rid):
    with session_scope() as s:
        r = s.scalars(select(Refund).where(Refund.refund_id == rid)).one()
        s.expunge(r)
        return r


def provider_refunds(sims):
    return sum(len(sim._refunds) for sim in sims.values())


def test_partial_then_final_refund_full_lifecycle(sims):
    pid = paid(sims)
    r1, a1 = ask(pid, 3000)
    assert refund_row(r1).status == R.PENDING_APPROVAL and load(pid).status == S.SUCCEEDED   # nothing moves before approval
    assert refunds.execute_refund(r1) == R.PENDING_APPROVAL and provider_refunds(sims) == 0   # cannot execute unapproved
    approve(a1)
    assert refund_row(r1).status == R.APPROVED
    assert refunds.execute_refund(r1) == R.COMPLETED
    p = load(pid)
    assert (p.status, p.refunded_paise) == (S.PARTIALLY_REFUNDED, 3000)
    r2, a2 = ask(pid, 7000)
    approve(a2)
    assert refunds.execute_refund(r2) == R.COMPLETED
    p = load(pid)
    assert (p.status, p.refunded_paise) == (S.REFUNDED, 10_000)
    assert provider_refunds(sims) == 2
    with session_scope() as s:
        types = [e.event_type for e in s.scalars(select(OutboxEvent).order_by(OutboxEvent.id))]
        assert types.count("REFUND_REQUESTED") == 2 and types.count("REFUND_COMPLETED") == 2
        assert s.scalars(select(AuditLog).where(AuditLog.action == "APPROVAL_APPROVED")).first()


def test_double_execution_is_a_noop(sims):
    pid = paid(sims)
    rid, ap = ask(pid, 2000)
    approve(ap)
    assert refunds.execute_refund(rid) == R.COMPLETED
    assert refunds.execute_refund(rid) == R.COMPLETED
    assert provider_refunds(sims) == 1 and load(pid).refunded_paise == 2000


def test_four_eyes_and_role_enforced(sims):
    pid = paid(sims)
    rid, ap = ask(pid, 1000, by="op@x.com")
    with pytest.raises(approvals.ApprovalForbidden, match="four-eyes"):
        approve(ap, by="op@x.com", role="ADMIN")
    for role in ("OPERATOR", "VIEWER"):
        with pytest.raises(approvals.ApprovalForbidden):
            approve(ap, by="other@x.com", role=role)
    assert refund_row(rid).status == R.PENDING_APPROVAL


def test_rejection_requires_reason_and_frees_the_reservation(sims):
    pid = paid(sims)
    rid, ap = ask(pid, 6000)
    with pytest.raises(approvals.ApprovalError, match="reason"):
        with session_scope() as s:
            approvals.decide(s, ap, approve=False, reviewer_id=None, reviewer_email="b@x.com", reviewer_role="APPROVER")
    with session_scope() as s:
        approvals.decide(s, ap, approve=False, reviewer_id=None, reviewer_email="b@x.com", reviewer_role="APPROVER", rejection_reason="duplicate claim")
    assert refund_row(rid).status == R.REJECTED
    with pytest.raises(approvals.AlreadyDecided):
        approve(ap)
    ask(pid, 10_000)                       # full amount is available again


def test_over_refund_counts_pending_requests(sims):
    pid = paid(sims)
    ask(pid, 6000)
    with pytest.raises(refunds.RefundRejected):
        ask(pid, 5000)                     # 6000 already reserved by a pending request
    ask(pid, 4000)                         # exactly the remainder
    with pytest.raises(refunds.RefundRejected):
        ask(pid, 1)


def test_concurrent_refund_requests_never_exceed_the_payment(sims):
    pid = paid(sims, amount=10_000)
    ok, rejected = [], []

    def go():
        try:
            ok.append(ask(pid, 2000))
        except refunds.RefundRejected:
            rejected.append(1)
    threads = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(ok) == 5 and len(rejected) == 7
    with session_scope() as s:
        assert refunds.reserved_paise(s, pid) == 10_000


def test_concurrent_approval_has_exactly_one_winner(sims):
    pid = paid(sims)
    _, ap = ask(pid, 1000)
    wins, losses = [], []

    def go(i):
        try:
            approve(ap, by=f"approver{i}@x.com")
            wins.append(i)
        except approvals.AlreadyDecided:
            losses.append(i)
    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(wins) == 1 and len(losses) == 7


def test_concurrent_execution_refunds_once(sims):
    pid = paid(sims)
    rid, ap = ask(pid, 4000)
    approve(ap)
    threads = [threading.Thread(target=refunds.execute_refund, args=(rid,)) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert refund_row(rid).status == R.COMPLETED and provider_refunds(sims) == 1 and load(pid).refunded_paise == 4000


def test_expired_approval_cannot_be_used_and_frees_amount(sims):
    pid = paid(sims)
    rid, ap = ask(pid, 5000)
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3)
    with pytest.raises(approvals.ApprovalExpired):
        with session_scope() as s:
            approvals.decide(s, ap, approve=True, reviewer_id=None, reviewer_email="b@x.com", reviewer_role="APPROVER", now=future)
    # raising rolled the expiry back; the sweeper (not a human) is what expires requests
    with session_scope() as s:
        assert approvals.expire_due(s, now=future) == 1
    assert refund_row(rid).status == R.EXPIRED
    ask(pid, 10_000)


def test_approval_is_bound_to_exact_parameters(sims):
    pid = paid(sims)
    rid, ap = ask(pid, 1000)
    approve(ap)
    with session_scope() as s:                                   # someone edits the amount after approval
        s.scalars(select(Refund).where(Refund.refund_id == rid)).one().amount_paise = 9000
    with pytest.raises(approvals.ApprovalError, match="params_hash"):
        refunds.execute_refund(rid)
    assert provider_refunds(sims) == 0


def test_idempotency_key_replays_and_conflicts(sims):
    pid = paid(sims)
    r1, a1 = ask(pid, 1000, key="rk1")
    r2, a2 = ask(pid, 1000, key="rk1")
    assert (r1, a1) == (r2, a2)
    with pytest.raises(refunds.RefundIdempotencyConflict):
        ask(pid, 2000, key="rk1")


def test_only_captured_payments_are_refundable(sims):
    pid = make_payment()
    with pytest.raises(refunds.RefundRejected) as e:
        ask(pid, 100)
    assert e.value.code == "PAYMENT_NOT_REFUNDABLE"


def test_refund_timeout_after_success_found_by_lookup_no_double_refund(sims):
    pid = paid(sims, scenario="REFUND_TIMEOUT_AFTER_SUCCESS")
    rid, ap = ask(pid, 2500)
    approve(ap)
    assert refunds.execute_refund(rid) == R.COMPLETED
    assert provider_refunds(sims) == 1 and load(pid).refunded_paise == 2500


def test_refund_timeout_not_processed_replays_same_key_once(sims):
    pid = paid(sims, scenario="REFUND_TIMEOUT_NOT_PROCESSED")
    rid, ap = ask(pid, 2500)
    approve(ap)
    assert refunds.execute_refund(rid) == R.COMPLETED
    assert provider_refunds(sims) == 1


def test_uncertain_refund_stays_reserved_opens_case_then_resolves(sims):
    pid = paid(sims, scenario="REFUND_TIMEOUT_AFTER_SUCCESS")
    for sim in sims.values():
        sim.lookup_down = True
    rid, ap = ask(pid, 4000)
    approve(ap)
    assert refunds.execute_refund(rid) == R.UNKNOWN
    assert load(pid).status == S.REFUND_PENDING and load(pid).refunded_paise == 0
    with session_scope() as s:
        assert refunds.reserved_paise(s, pid) == 4000                      # NOT freed: money may have moved
        assert s.scalars(select(ReconciliationCase).where(ReconciliationCase.case_type == "UNCERTAIN_REFUND")).first()
    with pytest.raises(refunds.RefundRejected):
        ask(pid, 7000)                                                     # would exceed paid once the unknown 4000 is counted
    for sim in sims.values():
        sim.lookup_down = False
    assert refunds.resolve_refund(rid) == R.COMPLETED
    assert provider_refunds(sims) == 1 and load(pid).refunded_paise == 4000 and load(pid).status == S.PARTIALLY_REFUNDED
    with session_scope() as s:
        assert s.scalars(select(ReconciliationCase).where(ReconciliationCase.case_type == "UNCERTAIN_REFUND")).one().status == "AUTO_RESOLVED"


def test_declined_refund_fails_and_restores_payment(sims):
    pid = paid(sims, scenario="REFUND_DECLINED")
    rid, ap = ask(pid, 4000)
    approve(ap)
    assert refunds.execute_refund(rid) == R.FAILED
    assert load(pid).status == S.SUCCEEDED and load(pid).refunded_paise == 0
    with session_scope() as s:
        assert refunds.reserved_paise(s, pid) == 0


def test_database_rejects_refund_total_above_payment(sims):
    pid = paid(sims)
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError
    with pytest.raises(IntegrityError):
        with session_scope() as s:
            s.execute(text("UPDATE payments SET refunded_paise = amount_paise + 1 WHERE payment_id = :p"), {"p": pid})
