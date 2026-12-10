"""Deterministic payment orchestration and safe failure recovery (no LLM in this path).

Three-phase execution so that no database transaction or row lock is held across a network call:

    Phase 1 (txn)  lock payment, select provider, create attempt, VALIDATED/PENDING -> PROCESSING
    Phase 2 (none) call the provider (and, on timeout, query it for the true outcome)
    Phase 3 (txn)  lock payment again and apply the outcome through the state machine

Crash safety: if a worker dies between phase 1 and 3 the payment sits in PROCESSING with an unfinished attempt.
`recover_stale()` converts that into REQUIRES_RECONCILIATION (never into FAILED) and resolves it by asking the provider.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import time
from dataclasses import dataclass

from sqlalchemy import func, select

from app.config import get_settings
from app.constants import EventType, PaymentStatus
from app.db import session_scope
from app.dispatch import get_dispatcher
from app.engine import InvalidTransition
from app.logging_setup import log, request_id_var
from app.models import FailureReason, Payment, PaymentAttempt, Provider, RecoveryLog, RetryAttempt
from app.providers import (ChargeResult, ProviderAdapter, ProviderLookupError, ProviderNotExecuted, ProviderRegistry,
                           ProviderTimeout, get_registry)
from app.services import circuit_breaker, events, failures, payments, routing
from app.services.audit import record_audit
from app.services.routing import NoProviderAvailable

logger = logging.getLogger("payshield.orchestrator")

SUCCESS, DECLINED, NOT_EXECUTED, UNKNOWN = "SUCCESS", "DECLINED", "NOT_EXECUTED", "UNKNOWN"


@dataclass
class AttemptPlan:
    payment_id: str
    attempt_id: int
    attempt_number: int
    provider_id: str
    idempotency_key: str
    amount_paise: int
    currency: str
    method: str
    scenario: str | None
    request_id: str
    forced_outcome: str | None = None          # sandbox only: caller dictates the provider result (v1 /simulate contract)
    forced_failure_code: str | None = None


@dataclass
class Outcome:
    kind: str                       # SUCCESS | DECLINED | NOT_EXECUTED | UNKNOWN
    code: str | None = None
    provider_reference: str | None = None
    latency_ms: float = 0.0
    resolved_by: str | None = None  # "status_lookup" | "idempotent_replay"
    detail: str = ""


@dataclass
class Followup:
    """What the caller must dispatch after the transaction committed."""
    retry_in: float | None = None
    resolve_in: float | None = None


# ───────────────────────── phase 1 ─────────────────────────
def prepare_attempt(payment_id: str, *, now: dt.datetime | None = None, force: bool = False,
                    failed_provider: str | None = None) -> tuple[AttemptPlan | None, Followup]:
    s = get_settings()
    now = now or events.utcnow()
    with session_scope() as session:
        p = payments.lock_payment(session, payment_id)
        if p.status not in (PaymentStatus.VALIDATED, PaymentStatus.PENDING):
            return None, Followup()                       # duplicate/late task delivery: harmless no-op
        if p.status == PaymentStatus.PENDING and not force and p.next_retry_at and p.next_retry_at > now:
            return None, Followup(retry_in=(p.next_retry_at - now).total_seconds())
        exclude = set((p.extra or {}).get("failed_providers", []))
        if failed_provider:
            exclude.add(failed_provider)
        decision = None
        for _ in range(4):                                # re-select if the half-open probe slot was taken meanwhile
            try:
                decision = routing.select_provider(session, amount_paise=p.amount_paise, currency=p.currency,
                                                   method=p.method, strategy=p.routing_strategy, exclude=exclude, now=now)
            except NoProviderAvailable as exc:
                return None, _no_provider(session, p, exc, now)
            if circuit_breaker.allow_request(session, decision["selected"], now):
                break
            exclude.add(decision["selected"])
            decision = None
        if decision is None:
            return None, _no_provider(session, p, NoProviderAvailable([]), now)
        provider_id = decision["selected"]
        n = p.attempt_count + 1
        key = f"{p.payment_id}:{provider_id}:{n}"
        attempt = PaymentAttempt(payment_id=p.payment_id, attempt_number=n, provider_id=provider_id, status="STARTED",
                                 idempotency_key=key, routing_decision=_slim(decision))
        session.add(attempt)
        p.attempt_count, p.provider_id, p.routing_strategy = n, provider_id, p.routing_strategy or decision["strategy"]
        p.next_retry_at = None
        session.flush()
        events.emit(session, EventType.PROVIDER_SELECTED, "payment", p.payment_id,
                    {"payment_id": p.payment_id, "provider_id": provider_id, "strategy": decision["strategy"],
                     "attempt_number": n, "explanation": decision["explanation"]},
                    dedupe_key=f"{p.payment_id}:provider:{n}")
        payments.change_status(session, p, PaymentStatus.PROCESSING,
                               data={"attempt_number": n, "provider_id": provider_id})
        return AttemptPlan(p.payment_id, attempt.id, n, provider_id, key, p.amount_paise, p.currency, p.method,
                           _scenario_for(p, n), request_id_var.get(),
                           (p.extra or {}).get("forced_outcome"), (p.extra or {}).get("forced_failure_code")), Followup()


ONE_SHOT_SCENARIOS = {"TRANSIENT_UNAVAILABLE", "TRANSIENT_RATE_LIMIT", "TRANSIENT_NETWORK", "TIMEOUT_NOT_PROCESSED", "TIMEOUT_AFTER_SUCCESS"}


def _scenario_for(p: Payment, attempt_number: int) -> str | None:
    """Fault-injection scenarios that model a single transient event fire on the first attempt only, so a failover to a
    different provider is not re-faulted by the same one-off event. Terminal scenarios (declines) apply to every attempt."""
    sc = p.sandbox_scenario
    return None if (sc and sc.upper() in ONE_SHOT_SCENARIOS and attempt_number > 1) else sc


def _slim(decision: dict) -> dict:
    return {k: decision[k] for k in ("strategy", "selected", "ranking", "excluded", "weights", "policy_version", "explanation")}


def _no_provider(session, p: Payment, exc: NoProviderAvailable, now: dt.datetime) -> Followup:
    """Nothing can take the payment right now. Nothing was sent anywhere, so retrying later is safe."""
    c = failures.classify("PROVIDER_UNAVAILABLE")
    session.add(FailureReason(payment_id=p.payment_id, failure_code=c.code, category=c.category,
                              description="No eligible provider (all disabled, unsupported or circuit-open).", retryable=True))
    session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=p.attempt_count, action="NO_PROVIDER_AVAILABLE",
                            classification=c.category, details={"excluded": exc.excluded}))
    return _retry_or_fail(session, p, c, now, from_status=p.status, confirmed_not_executed=False, provider_id=None)


# ───────────────────────── phase 2 ─────────────────────────
def execute_attempt(plan: AttemptPlan, registry: ProviderRegistry | None = None) -> Outcome:
    registry = registry or get_registry()
    s = get_settings()
    adapter = registry.get(plan.provider_id)
    t0 = time.perf_counter()
    token = request_id_var.set(plan.request_id)
    try:
        try:
            res = adapter.charge(payment_id=plan.payment_id, idempotency_key=plan.idempotency_key, amount_paise=plan.amount_paise,
                                 currency=plan.currency, method=plan.method, scenario=plan.scenario,
                                 outcome=plan.forced_outcome, failure_code=plan.forced_failure_code,
                                 timeout=s.provider_timeout_seconds, request_id=plan.request_id)
            latency = (time.perf_counter() - t0) * 1000
            if res.status == "SUCCESS":
                return Outcome(SUCCESS, provider_reference=res.provider_reference, latency_ms=latency)
            return Outcome(DECLINED, code=res.failure_code or "PROVIDER_REJECTION", latency_ms=latency)
        except ProviderNotExecuted as exc:
            return Outcome(NOT_EXECUTED, code=exc.code, latency_ms=(time.perf_counter() - t0) * 1000, detail=exc.detail)
        except ProviderTimeout as exc:
            # The request may have been processed. Ask the provider before concluding anything.
            out = resolve_by_lookup(adapter, plan.payment_id, plan.idempotency_key, plan.provider_id)
            out.latency_ms = (time.perf_counter() - t0) * 1000
            out.detail = out.detail or str(exc)[:200]
            return out
    finally:
        request_id_var.reset(token)


def _provider_caps(provider_id: str) -> tuple[bool, bool]:
    with session_scope() as session:
        p = session.get(Provider, provider_id)
        return (bool(p.idempotent_execution), bool(p.authoritative_lookup)) if p else (False, False)


def resolve_by_lookup(adapter: ProviderAdapter, payment_id: str, idempotency_key: str, provider_id: str) -> Outcome:
    """Query the provider for the real outcome of an attempt whose response we did not receive."""
    _, authoritative = _provider_caps(provider_id)
    try:
        found = adapter.lookup(payment_id, timeout=get_settings().provider_timeout_seconds)
    except ProviderLookupError as exc:
        return Outcome(UNKNOWN, code="PROVIDER_STATUS_UNKNOWN", detail=f"status lookup failed: {exc}"[:200])
    if found is not None and found.status == "SUCCESS":
        return Outcome(SUCCESS, provider_reference=found.provider_reference, resolved_by="status_lookup")
    mine = found is not None and (found.raw or {}).get("idempotency_key") == idempotency_key
    if mine:                                              # the provider executed *this* attempt and it failed
        return Outcome(DECLINED, code=found.failure_code or "PROVIDER_REJECTION", resolved_by="status_lookup")
    if authoritative:                                     # provider has no record of this attempt and its lookup is authoritative
        return Outcome(NOT_EXECUTED, code="PROVIDER_TIMEOUT", resolved_by="status_lookup",
                       detail="provider confirmed it never executed this attempt")
    return Outcome(UNKNOWN, code="PROVIDER_STATUS_UNKNOWN", detail="provider has no record but its lookup is not authoritative")


# ───────────────────────── phase 3 ─────────────────────────
def record_outcome(plan: AttemptPlan, outcome: Outcome, *, now: dt.datetime | None = None) -> Followup:
    now = now or events.utcnow()
    with session_scope() as session:
        p = payments.lock_payment(session, plan.payment_id)
        attempt = session.get(PaymentAttempt, plan.attempt_id)
        return _apply_outcome(session, p, attempt, outcome, now)


def _apply_outcome(session, p: Payment, attempt: PaymentAttempt, outcome: Outcome, now: dt.datetime) -> Followup:
    s = get_settings()
    attempt.finished_at = now
    attempt.latency_ms = round(outcome.latency_ms, 1) if outcome.latency_ms else attempt.latency_ms
    from_status = p.status
    if from_status not in (PaymentStatus.PROCESSING, PaymentStatus.REQUIRES_RECONCILIATION):
        # Someone else (reconciliation, an earlier delivery of this task) already settled the payment.
        attempt.status = "SUCCEEDED" if outcome.kind == SUCCESS else ("UNKNOWN" if outcome.kind == UNKNOWN else "FAILED")
        attempt.provider_reference = outcome.provider_reference
        session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=attempt.attempt_number, action="OUTCOME_AFTER_SETTLEMENT",
                                classification=outcome.kind, details={"payment_status": from_status, "provider_reference": outcome.provider_reference}))
        if outcome.kind == SUCCESS and from_status in (PaymentStatus.FAILED,):
            from app.services import reconciliation
            reconciliation.open_case(session, payment=p, case_type="STATUS_MISMATCH", provider_id=attempt.provider_id,
                                     provider_snapshot={"status": "SUCCESS", "provider_reference": outcome.provider_reference},
                                     note="Provider reports SUCCESS for a payment already marked FAILED (late response).")
        return Followup()

    if outcome.kind == SUCCESS:
        attempt.status, attempt.provider_reference = "SUCCEEDED", outcome.provider_reference
        p.provider_reference, p.failure_code, p.provider_id = outcome.provider_reference, None, attempt.provider_id
        circuit_breaker.record_success(session, attempt.provider_id, now)
        payments.change_status(session, p, PaymentStatus.SUCCEEDED,
                               data={"attempt_number": attempt.attempt_number, "resolved_by": outcome.resolved_by})
        if attempt.attempt_number > 1:
            events.emit(session, EventType.RETRY_COMPLETED, "payment", p.payment_id,
                        {"payment_id": p.payment_id, "attempt_number": attempt.attempt_number, "result": "SUCCEEDED"},
                        dedupe_key=f"{p.payment_id}:retry-done:{attempt.attempt_number}")
        session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=attempt.attempt_number,
                                action="OUTCOME_CONFIRMED", classification="SUCCESS", details={"resolved_by": outcome.resolved_by}))
        session.execute(RetryAttempt.__table__.update().where(RetryAttempt.payment_id == p.payment_id,
                                                              RetryAttempt.status == "SCHEDULED").values(status="COMPLETED", executed_at=now))
        return Followup()

    if outcome.kind == UNKNOWN:
        attempt.status = "UNKNOWN"
        attempt.failure_code, attempt.failure_category, attempt.retryable = "PROVIDER_STATUS_UNKNOWN", failures.UNKNOWN_OUTCOME, None
        circuit_breaker.record_failure(session, attempt.provider_id, now)
        extra = dict(p.extra or {})
        extra["resolution_attempts"] = int(extra.get("resolution_attempts", 0)) + 1
        p.extra = extra
        if from_status == PaymentStatus.PROCESSING:
            session.add(FailureReason(payment_id=p.payment_id, failure_code="PROVIDER_STATUS_UNKNOWN", category=failures.UNKNOWN_OUTCOME,
                                      description=failures.classify("PROVIDER_STATUS_UNKNOWN").description, retryable=False))
            payments.change_status(session, p, PaymentStatus.REQUIRES_RECONCILIATION,
                                   data={"attempt_number": attempt.attempt_number, "reason": outcome.detail})
        session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=attempt.attempt_number, action="UNKNOWN_OUTCOME_HELD",
                                classification=failures.UNKNOWN_OUTCOME, details={"detail": outcome.detail, "resolution_attempts": extra["resolution_attempts"]}))
        if extra["resolution_attempts"] > s.unknown_resolution_max_attempts:
            events.dead_letter(session, "RECOVERY", p.payment_id,
                               {"reason": "unknown outcome could not be resolved", "attempt": attempt.attempt_number},
                               outcome.detail or "unresolved", extra["resolution_attempts"])
            return Followup()
        return Followup(resolve_in=failures.backoff_delay(extra["resolution_attempts"], s.retry_base_seconds, s.retry_max_seconds))

    # DECLINED or NOT_EXECUTED: the provider told us (or confirmed) the payment was not captured.
    c = failures.classify(outcome.code)
    if outcome.kind == NOT_EXECUTED and outcome.resolved_by == "status_lookup" and not c.retryable:
        # The class says "unknown" (timeout), but an authoritative lookup has since PROVED the provider never executed it,
        # so this is now a known not-executed failure and a retry/failover cannot double-charge.
        c = dataclasses.replace(c, retryable=True, certainty="NOT_EXECUTED")
    attempt.status, attempt.failure_code, attempt.failure_category, attempt.retryable = "FAILED", c.code, c.category, c.retryable
    if failures.is_infrastructure_failure(c.code):
        circuit_breaker.record_failure(session, attempt.provider_id, now)
    else:
        circuit_breaker.record_success(session, attempt.provider_id, now)    # the provider answered correctly; a decline is not an outage
    session.add(FailureReason(payment_id=p.payment_id, failure_code=c.code, category=c.category, description=c.description, retryable=c.retryable))
    session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=attempt.attempt_number, action="ATTEMPT_FAILED",
                            classification=c.category, details={"code": c.code, "retryable": c.retryable, "certainty": c.certainty,
                                                                 "resolved_by": outcome.resolved_by, "provider_id": attempt.provider_id}))
    if attempt.attempt_number > 1:
        events.emit(session, EventType.RETRY_COMPLETED, "payment", p.payment_id,
                    {"payment_id": p.payment_id, "attempt_number": attempt.attempt_number, "result": "FAILED", "code": c.code},
                    dedupe_key=f"{p.payment_id}:retry-done:{attempt.attempt_number}")
    p.failure_code = c.code
    return _retry_or_fail(session, p, c, now, from_status=from_status, confirmed_not_executed=True, provider_id=attempt.provider_id)


def _retry_or_fail(session, p: Payment, c: failures.Classification, now: dt.datetime, *, from_status: str,
                   confirmed_not_executed: bool, provider_id: str | None) -> Followup:
    s = get_settings()
    retries_used = max(p.attempt_count - 1, 0)
    if c.retryable and retries_used < s.max_retries:
        delay = failures.backoff_delay(p.attempt_count or 1, s.retry_base_seconds, s.retry_max_seconds, c.backoff_multiplier)
        extra = dict(p.extra or {})
        if provider_id and confirmed_not_executed:
            fp = list(extra.get("failed_providers", []))
            if provider_id not in fp:
                fp.append(provider_id)
            extra["failed_providers"] = fp               # safe failover: the previous provider confirmed non-execution
        p.extra = extra
        p.next_retry_at = now + dt.timedelta(seconds=delay)
        number = session.scalar(select(func.count()).select_from(RetryAttempt).where(RetryAttempt.payment_id == p.payment_id)) + 1
        session.add(RetryAttempt(payment_id=p.payment_id, attempt_number=number, idempotency_key=f"auto:{p.payment_id}:{number}",
                                 status="SCHEDULED", failure_code=c.code, reason="automatic", scheduled_for=p.next_retry_at))
        payments.change_status(session, p, PaymentStatus.PENDING, data={"retry_in_seconds": delay, "failure_code": c.code})
        events.emit(session, EventType.RETRY_SCHEDULED, "payment", p.payment_id,
                    {"payment_id": p.payment_id, "retry_number": number, "delay_seconds": delay, "failure_code": c.code},
                    dedupe_key=f"{p.payment_id}:retry-sched:{number}")
        return Followup(retry_in=delay)
    payments.change_status(session, p, PaymentStatus.FAILED, data={"failure_code": c.code, "category": c.category})
    if c.retryable:                                      # retryable but out of attempts -> make it visible to operators
        session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=p.attempt_count, action="RETRIES_EXHAUSTED",
                                classification=c.category, details={"max_retries": s.max_retries}))
        events.dead_letter(session, "RECOVERY", p.payment_id, {"reason": "retries exhausted", "failure_code": c.code},
                           c.description, p.attempt_count)
    return Followup()


# ───────────────────────── entry points (called by Celery / inline dispatcher) ─────────────────────────
def _dispatch(follow: Followup, payment_id: str) -> None:
    d = get_dispatcher()
    if follow.retry_in is not None:
        d.process(payment_id, countdown=follow.retry_in)
    if follow.resolve_in is not None:
        d.resolve(payment_id, countdown=follow.resolve_in)
    d.relay_outbox()


def process_payment(payment_id: str, *, force: bool = False, registry: ProviderRegistry | None = None,
                    now: dt.datetime | None = None) -> str:
    """Run one attempt for a VALIDATED or retry-due PENDING payment. Returns the resulting payment status."""
    plan, follow = prepare_attempt(payment_id, force=force, now=now)
    if plan is None:
        _dispatch(follow, payment_id)
        return current_status(payment_id)
    outcome = execute_attempt(plan, registry)
    follow = record_outcome(plan, outcome, now=now)
    log(logger, logging.INFO, "attempt finished", payment_id=payment_id, provider=plan.provider_id,
        attempt=plan.attempt_number, outcome=outcome.kind, code=outcome.code)
    _dispatch(follow, payment_id)
    return current_status(payment_id)


def current_status(payment_id: str) -> str:
    with session_scope() as session:
        return payments.get_payment(session, payment_id).status


def resolve_unknown(payment_id: str, *, force: bool = False, registry: ProviderRegistry | None = None,
                    now: dt.datetime | None = None) -> str:
    """Resolve a REQUIRES_RECONCILIATION payment by asking the provider; never retries blindly.

    * provider has SUCCESS            -> SUCCEEDED
    * provider executed and FAILED    -> FAILED (or PENDING for a retryable code)
    * provider confirms NOT executed  -> PENDING, with the provider excluded (safe failover)
    * still unknown, provider offers idempotent execution -> replay the SAME key (the provider dedupes)
    * still unknown                   -> stay put, back off, finally dead-letter for a human
    """
    registry = registry or get_registry()
    now = now or events.utcnow()
    with session_scope() as session:
        p = payments.get_payment(session, payment_id)
        if p.status != PaymentStatus.REQUIRES_RECONCILIATION:
            return p.status
        attempt = session.scalars(select(PaymentAttempt).where(PaymentAttempt.payment_id == payment_id)
                                  .order_by(PaymentAttempt.attempt_number.desc())).first()
        plan = AttemptPlan(p.payment_id, attempt.id, attempt.attempt_number, attempt.provider_id, attempt.idempotency_key,
                           p.amount_paise, p.currency, p.method, _scenario_for(p, attempt.attempt_number), request_id_var.get())
    adapter = registry.get(plan.provider_id)
    outcome = resolve_by_lookup(adapter, plan.payment_id, plan.idempotency_key, plan.provider_id)
    if outcome.kind == UNKNOWN:
        idempotent, authoritative = _provider_caps(plan.provider_id)
        if idempotent and not authoritative:
            try:                                          # same key => provider executes at most once
                res = adapter.charge(payment_id=plan.payment_id, idempotency_key=plan.idempotency_key, amount_paise=plan.amount_paise,
                                     currency=plan.currency, method=plan.method, scenario=plan.scenario,
                                     timeout=get_settings().provider_timeout_seconds)
                outcome = (Outcome(SUCCESS, provider_reference=res.provider_reference, resolved_by="idempotent_replay")
                           if res.status == "SUCCESS" else Outcome(DECLINED, code=res.failure_code, resolved_by="idempotent_replay"))
            except ProviderNotExecuted as exc:
                outcome = Outcome(UNKNOWN, code=exc.code, detail=str(exc))
            except ProviderTimeout as exc:
                outcome = Outcome(UNKNOWN, code="PROVIDER_STATUS_UNKNOWN", detail=str(exc))
    with session_scope() as session:
        p = payments.lock_payment(session, payment_id)
        if p.status != PaymentStatus.REQUIRES_RECONCILIATION:
            return p.status
        attempt = session.get(PaymentAttempt, plan.attempt_id)
        if outcome.kind == NOT_EXECUTED:
            # confirmed: the earlier attempt never ran -> retry (provider excluded for failover)
            attempt.status, attempt.finished_at = "FAILED", now
            attempt.failure_code, attempt.failure_category, attempt.retryable = "PROVIDER_TIMEOUT", failures.PROVIDER_TIMEOUT, True
            session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=attempt.attempt_number, action="CONFIRMED_NOT_EXECUTED",
                                    classification=failures.PROVIDER_TIMEOUT, details={"provider_id": attempt.provider_id}))
            extra = dict(p.extra or {})
            extra["failed_providers"] = sorted(set(extra.get("failed_providers", [])) | {attempt.provider_id})
            p.extra = extra
            payments.change_status(session, p, PaymentStatus.PENDING, data={"reason": "confirmed not executed; safe to retry"})
            p.next_retry_at = now
            follow = Followup(retry_in=0)
        else:
            follow = _apply_outcome(session, p, attempt, outcome, now)
    _dispatch(follow, payment_id)
    return current_status(payment_id)


def recover_stale(*, now: dt.datetime | None = None) -> dict:
    """Beat task. Re-drives work lost to a worker crash or a broker outage – safely."""
    s = get_settings()
    now = now or events.utcnow()
    cutoff = now - dt.timedelta(seconds=s.stale_payment_seconds)
    stats = {"redispatched": 0, "held_for_reconciliation": 0, "resolve_scheduled": 0}
    held: list[str] = []
    with session_scope() as session:
        stuck = session.scalars(select(Payment).where(Payment.status == PaymentStatus.PROCESSING, Payment.updated_at < cutoff)
                                .with_for_update(skip_locked=True)).all()
        for p in stuck:
            # A worker died mid-attempt: the provider may have executed it. Hold for reconciliation; never assume failure.
            attempt = session.scalars(select(PaymentAttempt).where(PaymentAttempt.payment_id == p.payment_id)
                                      .order_by(PaymentAttempt.attempt_number.desc())).first()
            if attempt is not None and attempt.finished_at is None:
                attempt.status, attempt.finished_at = "UNKNOWN", now
                attempt.failure_code, attempt.failure_category = "PROVIDER_STATUS_UNKNOWN", failures.UNKNOWN_OUTCOME
            session.add(RecoveryLog(payment_id=p.payment_id, attempt_number=p.attempt_count, action="STALE_PROCESSING_HELD",
                                    classification=failures.UNKNOWN_OUTCOME, details={"stale_since": p.updated_at.isoformat()}))
            payments.change_status(session, p, PaymentStatus.REQUIRES_RECONCILIATION, data={"reason": "worker lost during attempt"})
            held.append(p.payment_id)
        validated = [x.payment_id for x in session.scalars(select(Payment).where(
            Payment.status == PaymentStatus.VALIDATED, Payment.updated_at < cutoff).limit(200))]
        due_retry = [x.payment_id for x in session.scalars(select(Payment).where(
            Payment.status == PaymentStatus.PENDING, Payment.next_retry_at.is_not(None), Payment.next_retry_at < cutoff).limit(200))]
        uncertain = [x.payment_id for x in session.scalars(select(Payment).where(
            Payment.status == PaymentStatus.REQUIRES_RECONCILIATION, Payment.updated_at < cutoff).limit(200))]
    d = get_dispatcher()
    for pid in validated + due_retry:
        d.process(pid)
        stats["redispatched"] += 1
    for pid in set(held) | set(uncertain):
        d.resolve(pid)
        stats["resolve_scheduled"] += 1
    stats["held_for_reconciliation"] = len(held)
    d.relay_outbox()
    return stats


def manual_retry(session, payment_id: str, *, idempotency_key: str, reason: str, actor: str) -> dict:
    """v1-compatible operator retry for a FAILED payment whose last failure was retryable."""
    from app.engine import get_engine
    s = get_settings()
    p = payments.lock_payment(session, payment_id)
    prior = session.scalars(select(RetryAttempt).where(RetryAttempt.payment_id == payment_id,
                                                      RetryAttempt.idempotency_key == idempotency_key)).first()
    if prior:
        return {"payment_id": payment_id, "attempt_number": prior.attempt_number, "status": prior.status, "replayed": True}
    if p.status != PaymentStatus.FAILED:
        raise InvalidTransition(p.status, PaymentStatus.PENDING)
    fr = session.scalars(select(FailureReason).where(FailureReason.payment_id == payment_id)
                         .order_by(FailureReason.created_at.desc(), FailureReason.id.desc())).first()
    if not fr or not fr.retryable:
        raise payments.ValidationFailed("This failure reason is not eligible for retry")
    manual = session.scalar(select(func.count()).select_from(RetryAttempt).where(
        RetryAttempt.payment_id == payment_id, RetryAttempt.reason != "automatic")) or 0
    if manual >= s.max_retries:
        raise payments.ValidationFailed(f"Maximum of {s.max_retries} manual retry attempts reached")
    if not get_engine().retry_allowed(p.status, PaymentStatus.PENDING):
        raise InvalidTransition(p.status, PaymentStatus.PENDING)
    total = session.scalar(select(func.count()).select_from(RetryAttempt).where(RetryAttempt.payment_id == payment_id)) + 1
    session.add(RetryAttempt(payment_id=payment_id, attempt_number=total, idempotency_key=idempotency_key, status="SCHEDULED",
                             failure_code=fr.failure_code, reason=reason[:120], scheduled_for=events.utcnow()))
    p.next_retry_at = events.utcnow()
    payments.change_status(session, p, PaymentStatus.PENDING, actor=actor, data={"manual_retry": total, "reason": reason})
    events.emit(session, EventType.RETRY_SCHEDULED, "payment", payment_id,
                {"payment_id": payment_id, "retry_number": total, "manual": True}, dedupe_key=f"{payment_id}:retry-sched:{total}")
    record_audit(session, "PAYMENT_RETRY_SCHEDULED", "payment", payment_id, {"attempt_number": total, "failure_code": fr.failure_code}, actor=actor)
    return {"payment_id": payment_id, "attempt_number": total, "status": "SCHEDULED", "replayed": False}
