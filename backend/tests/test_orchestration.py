"""Orchestration, safe recovery, circuit breaker, routing. Real PostgreSQL + real C++ engine; providers are in-process sims."""
import datetime as dt
import threading
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.constants import PaymentStatus as S
from app.db import session_scope
from app.models import (CircuitBreakerState, DeadLetter, FailureReason, OutboxEvent, Payment, PaymentAttempt, PaymentEvent,
                        RecoveryLog, ReconciliationCase)
from app.services import circuit_breaker, orchestrator, payments, routing
from app.services.routing import ProviderStats, score_providers
from tests.conftest import load, make_payment


def run(pid, **kw):
    return orchestrator.process_payment(pid, force=True, **kw)


def attempts(pid):
    with session_scope() as s:
        return [(a.attempt_number, a.provider_id, a.status, a.failure_code) for a in
                s.scalars(select(PaymentAttempt).where(PaymentAttempt.payment_id == pid).order_by(PaymentAttempt.attempt_number))]


def executions(sims, pid):
    return sum(sim.successful_executions(pid) for sim in sims.values())


# ───────────────────────── happy path ─────────────────────────
def test_successful_payment_end_to_end(sims, recorder):
    pid = make_payment()
    assert load(pid).status == S.VALIDATED
    assert run(pid) == S.SUCCEEDED
    p = load(pid)
    assert p.provider_reference and p.provider_id in sims and p.attempt_count == 1 and p.completed_at
    assert executions(sims, pid) == 1
    with session_scope() as s:
        types = [e.event_type for e in s.scalars(select(OutboxEvent).order_by(OutboxEvent.id))]
        hist = [e.new_status for e in s.scalars(select(PaymentEvent).where(PaymentEvent.payment_id == pid).order_by(PaymentEvent.id))]
    assert types == ["PAYMENT_CREATED", "PAYMENT_VALIDATED", "PROVIDER_SELECTED", "PAYMENT_PROCESSING", "PAYMENT_SUCCEEDED"]
    assert hist == ["CREATED", "VALIDATED", "PROCESSING", "SUCCEEDED"]


def test_processing_is_idempotent_under_duplicate_task_delivery(sims):
    pid = make_payment()
    assert run(pid) == S.SUCCEEDED
    assert run(pid) == S.SUCCEEDED          # second delivery of the same task: no-op
    assert load(pid).attempt_count == 1 and executions(sims, pid) == 1


def test_success_requires_provider_reference():
    pid = make_payment()
    with session_scope() as s:
        p = payments.lock_payment(s, pid)
        payments.change_status(s, p, S.PROCESSING)
        with pytest.raises(payments.UnsafeTransition):
            payments.change_status(s, p, S.SUCCEEDED)
    # ... and the database refuses it even if application code is bypassed
    with pytest.raises(IntegrityError):
        with session_scope() as s:
            s.execute(text("UPDATE payments SET status='SUCCEEDED' WHERE payment_id=:p"), {"p": pid})


# ───────────────────────── idempotency ─────────────────────────
def test_duplicate_request_replays_same_payment():
    key = "idem-1"
    a = make_payment(key=key)
    b = make_payment(key=key)
    assert a == b
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Payment)) == 1


def test_same_key_different_body_conflicts():
    make_payment(key="k", amount=100)
    with pytest.raises(payments.IdempotencyConflict):
        make_payment(key="k", amount=200)


def test_idempotency_under_concurrency():
    key, results, errors = "race-key", [], []

    def go():
        try:
            results.append(make_payment(key=key))
        except Exception as exc:  # noqa
            errors.append(exc)
    threads = [threading.Thread(target=go) for _ in range(24)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and len(set(results)) == 1
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(Payment)) == 1
        assert s.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.event_type == "PAYMENT_CREATED")) == 1


def test_validation_rejects_bad_requests():
    with pytest.raises(payments.ValidationFailed):
        make_payment(amount=0)
    with pytest.raises(payments.ValidationFailed):
        make_payment(currency="JPY")


# ───────────────────────── failures and classification ─────────────────────────
def test_business_decline_is_final_and_does_not_trip_circuit(sims):
    pid = make_payment(scenario="DECLINE_INSUFFICIENT_FUNDS")
    assert run(pid) == S.FAILED
    p = load(pid)
    assert p.failure_code == "INSUFFICIENT_FUNDS" and p.attempt_count == 1
    with session_scope() as s:
        fr = s.scalars(select(FailureReason).where(FailureReason.payment_id == pid)).one()
        assert (fr.category, fr.retryable) == ("INSUFFICIENT_FUNDS", False)
        assert s.get(CircuitBreakerState, p.provider_id).consecutive_failures == 0


def test_transient_unavailable_retries_with_backoff_then_succeeds(sims, recorder):
    pid = make_payment(scenario="TRANSIENT_UNAVAILABLE")
    assert run(pid) == S.PENDING                       # first provider answered 503 -> retry scheduled
    p = load(pid)
    assert p.next_retry_at > dt.datetime.now(dt.timezone.utc)
    first_provider = attempts(pid)[0][1]
    assert ("process", pid) == recorder.calls[0][:2] and recorder.calls[0][2] > 0      # delayed re-dispatch
    assert run(pid) == S.SUCCEEDED
    rows = attempts(pid)
    assert [r[2] for r in rows] == ["FAILED", "SUCCEEDED"] and rows[0][1] != rows[1][1]   # failed over to a different provider
    assert executions(sims, pid) == 1
    assert p.payment_id == load(pid).payment_id         # same logical payment across attempts


def test_rate_limit_is_retried(sims):
    pid = make_payment(scenario="TRANSIENT_RATE_LIMIT")
    assert run(pid) == S.PENDING
    assert run(pid) == S.SUCCEEDED


def test_retries_exhausted_ends_failed_and_dead_letters(sims):
    for sim in sims.values():
        sim.unavailable = True
    pid = make_payment()
    status = None
    for _ in range(6):
        status = run(pid)
        if status == S.FAILED:
            break
    assert status == S.FAILED
    assert load(pid).attempt_count <= 4                 # 1 + MAX_RETRIES(3)
    with session_scope() as s:
        assert s.scalars(select(DeadLetter).where(DeadLetter.source == "RECOVERY", DeadLetter.ref_id == pid)).first()
        assert s.scalars(select(RecoveryLog).where(RecoveryLog.payment_id == pid, RecoveryLog.action == "RETRIES_EXHAUSTED")).first()


# ───────────────────────── the critical safety requirement: uncertain outcomes ─────────────────────────
def test_timeout_after_success_resolves_by_lookup_without_double_charge(sims):
    pid = make_payment(scenario="TIMEOUT_AFTER_SUCCESS")
    assert run(pid) == S.SUCCEEDED                      # provider executed; response lost; status lookup found it
    assert load(pid).attempt_count == 1
    assert executions(sims, pid) == 1
    with session_scope() as s:
        log = s.scalars(select(RecoveryLog).where(RecoveryLog.payment_id == pid, RecoveryLog.action == "OUTCOME_CONFIRMED")).one()
        assert log.details["resolved_by"] == "status_lookup"


def test_timeout_not_processed_is_confirmed_then_failed_over(sims):
    pid = make_payment(scenario="TIMEOUT_NOT_PROCESSED")
    assert run(pid) == S.PENDING                        # authoritative lookup: provider never executed it
    assert run(pid) == S.SUCCEEDED
    rows = attempts(pid)
    assert rows[0][2] == "FAILED" and rows[1][2] == "SUCCEEDED" and rows[0][1] != rows[1][1]
    assert executions(sims, pid) == 1


def test_timeout_with_lookup_down_holds_payment_and_never_retries(sims):
    pid = make_payment(scenario="TIMEOUT_AFTER_SUCCESS")
    for sim in sims.values():
        sim.lookup_down = True
    assert run(pid) == S.REQUIRES_RECONCILIATION        # NOT failed, NOT retried
    assert [a[2] for a in attempts(pid)] == ["UNKNOWN"]
    assert load(pid).attempt_count == 1
    assert executions(sims, pid) == 1                   # the one real execution; nothing else was sent
    # a second dispatch must not create a second attempt
    assert run(pid) == S.REQUIRES_RECONCILIATION and load(pid).attempt_count == 1
    # provider recovers -> resolve finds the truth
    for sim in sims.values():
        sim.lookup_down = False
    assert orchestrator.resolve_unknown(pid) == S.SUCCEEDED
    assert executions(sims, pid) == 1 and load(pid).provider_reference


def test_unknown_resolved_as_not_executed_allows_safe_failover(sims):
    pid = make_payment(scenario="TIMEOUT_NOT_PROCESSED")
    for sim in sims.values():
        sim.lookup_down = True
    assert run(pid) == S.REQUIRES_RECONCILIATION
    for sim in sims.values():
        sim.lookup_down = False
    assert orchestrator.resolve_unknown(pid) == S.PENDING     # confirmed not executed
    assert run(pid) == S.SUCCEEDED
    assert executions(sims, pid) == 1 and attempts(pid)[0][2] == "FAILED"


def test_non_authoritative_non_idempotent_provider_stays_uncertain_then_dead_letters(sims):
    with session_scope() as s:
        from app.models import Provider
        for p in s.scalars(select(Provider)):
            p.authoritative_lookup, p.idempotent_execution = False, False
    pid = make_payment(scenario="TIMEOUT_NOT_PROCESSED")
    assert run(pid) == S.REQUIRES_RECONCILIATION        # "no record" proves nothing from a non-authoritative provider
    for _ in range(6):
        orchestrator.resolve_unknown(pid)
    assert load(pid).status == S.REQUIRES_RECONCILIATION and load(pid).attempt_count == 1
    assert executions(sims, pid) == 0
    with session_scope() as s:
        assert s.scalars(select(DeadLetter).where(DeadLetter.ref_id == pid)).first()


def test_idempotent_provider_replays_same_key_to_resolve(sims):
    with session_scope() as s:
        from app.models import Provider
        for p in s.scalars(select(Provider)):
            p.authoritative_lookup, p.idempotent_execution = False, True
    pid = make_payment(scenario="TIMEOUT_NOT_PROCESSED")
    assert run(pid) == S.REQUIRES_RECONCILIATION
    assert orchestrator.resolve_unknown(pid) == S.SUCCEEDED   # same idempotency key -> provider executes exactly once
    assert executions(sims, pid) == 1 and load(pid).attempt_count == 1


def test_worker_crash_mid_attempt_is_recovered_safely(sims):
    pid = make_payment()
    plan, _ = orchestrator.prepare_attempt(pid, force=True)         # worker dies right after phase 1 ...
    assert plan and load(pid).status == S.PROCESSING
    sims[plan.provider_id].charge({"payment_id": pid, "idempotency_key": plan.idempotency_key, "amount_paise": 10000})  # ... provider did execute it
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=600)
    stats = orchestrator.recover_stale(now=future)
    assert stats["held_for_reconciliation"] == 1
    assert load(pid).status == S.REQUIRES_RECONCILIATION             # never FAILED, never blindly retried
    assert orchestrator.resolve_unknown(pid) == S.SUCCEEDED
    assert executions(sims, pid) == 1


def test_recover_stale_redispatches_lost_validated_payments(sims, recorder):
    pid = make_payment()
    future = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=600)
    assert orchestrator.recover_stale(now=future)["redispatched"] == 1
    assert ("process", pid, 0) in recorder.calls


# ───────────────────────── manual retry (v1 API semantics) ─────────────────────────
def test_manual_retry_rules(sims):
    for sim in sims.values():
        sim.unavailable = True
    pid = make_payment()
    while run(pid) != S.FAILED:
        pass
    for sim in sims.values():
        sim.unavailable = False
    with session_scope() as s:
        r = orchestrator.manual_retry(s, pid, idempotency_key="r1", reason="ops", actor="op@x")
    assert r["status"] == "SCHEDULED" and not r["replayed"]
    with session_scope() as s:
        assert orchestrator.manual_retry(s, pid, idempotency_key="r1", reason="ops", actor="op@x")["replayed"]
    assert run(pid) == S.SUCCEEDED
    with pytest.raises(Exception):                      # SUCCEEDED payments cannot be retried
        with session_scope() as s:
            orchestrator.manual_retry(s, pid, idempotency_key="r2", reason="x", actor="op@x")


def test_non_retryable_failure_cannot_be_manually_retried(sims):
    pid = make_payment(scenario="DECLINE_BANK")
    assert run(pid) == S.FAILED
    with pytest.raises(payments.ValidationFailed):
        with session_scope() as s:
            orchestrator.manual_retry(s, pid, idempotency_key="r1", reason="x", actor="op@x")


# ───────────────────────── circuit breaker ─────────────────────────
def test_circuit_opens_blocks_routing_and_recovers_via_half_open(sims):
    now = dt.datetime.now(dt.timezone.utc)
    with session_scope() as s:
        for _ in range(3):
            opened = circuit_breaker.record_failure(s, "beta", now)
        assert opened and circuit_breaker.snapshot(s, "beta")["state"] == "OPEN"
        assert not circuit_breaker.allow_request(s, "beta", now + dt.timedelta(seconds=5))
        assert not circuit_breaker.is_routable(s, "beta", now + dt.timedelta(seconds=5))
        decision = routing.select_provider(s, amount_paise=100, currency="INR", method="UPI", strategy="speed", now=now)
        assert decision["selected"] != "beta" and any(e["provider_id"] == "beta" and "circuit" in e["reason"] for e in decision["excluded"])
        later = now + dt.timedelta(seconds=31)
        assert circuit_breaker.allow_request(s, "beta", later)         # first caller gets the probe
        assert not circuit_breaker.allow_request(s, "beta", later)     # second caller does not
        circuit_breaker.record_success(s, "beta", later)
        assert circuit_breaker.snapshot(s, "beta")["state"] == "CLOSED"


def test_failed_half_open_probe_reopens(sims):
    now = dt.datetime.now(dt.timezone.utc)
    with session_scope() as s:
        for _ in range(3):
            circuit_breaker.record_failure(s, "gamma", now)
        later = now + dt.timedelta(seconds=40)
        assert circuit_breaker.allow_request(s, "gamma", later)
        assert circuit_breaker.record_failure(s, "gamma", later)
        assert circuit_breaker.snapshot(s, "gamma")["state"] == "OPEN"


def test_provider_outage_trips_circuit_and_traffic_fails_over(sims):
    sims["beta"].unavailable = True
    for _ in range(4):
        pid = make_payment(amount=500, strategy="speed")     # speed prefers beta
        for _ in range(4):
            if run(pid) in (S.SUCCEEDED, S.FAILED):
                break
        assert load(pid).status == S.SUCCEEDED
    with session_scope() as s:
        assert circuit_breaker.snapshot(s, "beta")["state"] == "OPEN"


# ───────────────────────── routing ─────────────────────────
A = ProviderStats("A", "Provider A", 97, 120, 500)
B = ProviderStats("B", "Provider B", 92, 80, 300)
C = ProviderStats("C", "Provider C", 99, 180, 700)


@pytest.mark.parametrize("strategy,winner", [("reliability", "C"), ("speed", "B"), ("cost", "B"), ("balanced", "A")])
def test_strategies_on_the_specification_example(strategy, winner):
    ranking = score_providers([A, B, C], strategy)
    assert ranking[0]["provider_id"] == winner
    assert score_providers([C, A, B], strategy) == ranking            # input order never matters (deterministic)


def test_balanced_scores_are_exact():
    r = {x["provider_id"]: x["score"] for x in score_providers([A, B, C], "balanced")}
    assert r == {"A": 0.6371, "B": 0.5, "C": 0.5}


def test_adaptive_penalises_deteriorating_provider():
    worse_a = ProviderStats("A", "Provider A", 97, 120, 500, trend_delta=-30)
    assert score_providers([A, B, C], "adaptive")[0]["provider_id"] == "A"
    assert score_providers([worse_a, B, C], "adaptive")[0]["provider_id"] != "A"


def test_routing_filters_unsupported_currency_and_method(sims):
    with session_scope() as s:
        d = routing.select_provider(s, amount_paise=100, currency="USD", method="UPI", strategy="cost")
        assert d["selected"] == "beta" and {e["provider_id"] for e in d["excluded"]} == {"gamma"}
        d = routing.select_provider(s, amount_paise=100, currency="INR", method="Wallet", strategy="cost")
        assert d["selected"] == "beta"        # gamma is cheapest but does not support Wallet
        # only alpha supports EUR: excluding it falls back to it as a last resort (the earlier failure was confirmed safe) ...
        d = routing.select_provider(s, amount_paise=100, currency="EUR", method="Wallet", exclude=("alpha",))
        assert d["selected"] == "alpha"
        # ... but a disabled provider is never used
        from app.models import Provider
        s.get(Provider, "alpha").enabled = False
        s.flush()
        with pytest.raises(routing.NoProviderAvailable):
            routing.select_provider(s, amount_paise=100, currency="EUR", method="Wallet")


def test_routing_learns_from_observed_attempts(sims):
    with session_scope() as s:
        for i in range(40):
            s.add(PaymentAttempt(payment_id=_dummy_payment(s, i), attempt_number=1, provider_id="beta", status="FAILED",
                                 idempotency_key=f"x{i}", failure_code="PROVIDER_UNAVAILABLE", failure_category="PROVIDER_UNAVAILABLE",
                                 retryable=True, latency_ms=900, finished_at=dt.datetime.now(dt.timezone.utc)))
        s.flush()
        d = routing.select_provider(s, amount_paise=100, currency="INR", method="UPI", strategy="reliability")
        by = {r["provider_id"]: r for r in d["ranking"]}
        assert by["beta"]["success_rate"] < 50 and d["selected"] == "alpha"


def _dummy_payment(s, i):
    p = Payment(payment_id=f"PAY-DUMMY{i}", idempotency_key=f"dk{i}", request_fingerprint="f", customer_name="x", customer_email="x@x.com",
                amount_paise=1, currency="INR", method="UPI", status="FAILED")
    s.add(p)
    s.flush()
    return p.payment_id


def test_inline_pipeline_runs_to_completion_including_relay(sims, inline):
    pid = make_payment(scenario="TRANSIENT_UNAVAILABLE")
    # prepare+execute via inline dispatcher: the retry is driven synchronously
    assert orchestrator.process_payment(pid, force=True) == S.SUCCEEDED
    with session_scope() as s:
        assert s.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.status == "PUBLISHED")) > 0
