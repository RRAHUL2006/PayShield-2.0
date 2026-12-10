"""Automatic reconciliation: compare PayShield's records with provider records, open cases, auto-resolve ONLY when
independent provider evidence and the configured policy allow it, escalate everything else, and record every action.

Nothing in this module consults an LLM. The Reconciliation *Agent* may summarise cases and recommend actions; it cannot
change a financial record.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import uuid

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import EventType, PaymentStatus
from app.db import session_scope
from app.logging_setup import log
from app.models import (OutboxEvent, Payment, PaymentAttempt, ReconciliationCase, ReconciliationItem, ReconciliationRun,
                        SystemSetting)
from app.providers import ProviderLookupError, ProviderRegistry, get_registry
from app.services import events, locks, payments
from app.services.audit import record_audit

logger = logging.getLogger("payshield.reconciliation")
PROVIDER_TO_INTERNAL = {"SUCCESS": "SUCCEEDED", "SUCCEEDED": "SUCCEEDED", "FAILED": "FAILED", "PENDING": "PENDING", "REFUNDED": "REFUNDED"}
UNSETTLED = (PaymentStatus.PENDING, PaymentStatus.PROCESSING, PaymentStatus.REQUIRES_RECONCILIATION)


def policy(session: Session) -> dict:
    row = session.get(SystemSetting, "reconciliation.policy")
    return {"auto_resolve_pending_to_succeeded": True, "auto_resolve_pending_to_failed": True,
            "auto_resolve_failed_to_succeeded": False, "amount_tolerance_paise": 0, "settlement_fee_tolerance_paise": 1,
            **(row.value if row else {})}


def _append(case: ReconciliationCase, action: str, actor: str, detail: str, **extra) -> None:
    case.history = [*case.history, {"at": events.utcnow().isoformat(), "action": action, "actor": actor, "detail": detail, **extra}]
    case.updated_at = events.utcnow()


def open_case(session: Session, *, payment: Payment | None, case_type: str, provider_id: str | None,
              provider_snapshot: dict, note: str, run_id: int | None = None, payment_id: str | None = None,
              provider_reference: str | None = None, actor: str = "reconciliation-engine") -> ReconciliationCase:
    pid = payment.payment_id if payment else payment_id
    snapshot = ({"status": payment.status, "amount_paise": payment.amount_paise, "currency": payment.currency,
                 "provider_reference": payment.provider_reference, "provider_id": payment.provider_id} if payment else {})
    case_id = "CASE-" + uuid.uuid4().hex[:12].upper()
    result = session.execute(
        pg_insert(ReconciliationCase).values(
            case_id=case_id, run_id=run_id, payment_id=pid, provider_id=provider_id, provider_reference=provider_reference or provider_snapshot.get("provider_reference"),
            case_type=case_type, status="OPEN", internal_snapshot=snapshot, provider_snapshot=provider_snapshot, evidence={},
            history=[{"at": events.utcnow().isoformat(), "action": "OPENED", "actor": actor, "detail": note}])
        .on_conflict_do_nothing(index_elements=["payment_id", "case_type"],
                                index_where=text("status IN ('OPEN','ESCALATED') AND payment_id IS NOT NULL"))
        .returning(ReconciliationCase.id)).scalar_one_or_none()
    if result is None:                                    # an active case of this type already exists -> keep it, add the sighting
        case = session.scalars(select(ReconciliationCase).where(
            ReconciliationCase.payment_id == pid, ReconciliationCase.case_type == case_type,
            ReconciliationCase.status.in_(["OPEN", "ESCALATED"]))).one()
        _append(case, "SIGHTED_AGAIN", actor, note)
        return case
    case = session.scalars(select(ReconciliationCase).where(ReconciliationCase.id == result)).one()
    events.emit(session, EventType.RECONCILIATION_CASE_OPENED, "reconciliation_case", case.case_id,
                {"case_id": case.case_id, "payment_id": pid, "case_type": case_type, "provider_id": provider_id},
                dedupe_key=f"case-opened:{case.case_id}")
    record_audit(session, "RECONCILIATION_CASE_OPENED", "reconciliation_case", case.case_id,
                 {"payment_id": pid, "case_type": case_type, "note": note}, actor=actor)
    return case


def _close(session: Session, case: ReconciliationCase, status: str, resolution: str, actor: str, evidence: dict | None = None) -> None:
    case.status, case.resolution, case.resolved_by, case.resolved_at = status, resolution, actor, events.utcnow()
    if evidence:
        case.evidence = {**case.evidence, **evidence}
    _append(case, status, actor, resolution)
    record_audit(session, f"RECONCILIATION_CASE_{status}", "reconciliation_case", case.case_id,
                 {"payment_id": case.payment_id, "resolution": resolution}, actor=actor)


def recon_escalation(session: Session, ev: OutboxEvent) -> None:
    """Outbox consumer: an uncertain payment gets a case; when the payment is settled by provider evidence the case closes."""
    pid = ev.payload.get("payment_id")
    if not pid:
        return
    if ev.event_type == EventType.PAYMENT_REQUIRES_RECONCILIATION:
        p = payments.get_payment(session, pid)
        open_case(session, payment=p, case_type="UNCERTAIN_OUTCOME", provider_id=p.provider_id,
                  provider_snapshot={"status": "UNKNOWN"}, note="Provider outcome unknown after timeout/crash; held for reconciliation.")
    elif ev.event_type in (EventType.PAYMENT_SUCCEEDED, EventType.PAYMENT_FAILED, EventType.PAYMENT_PENDING):
        for case in session.scalars(select(ReconciliationCase).where(
                ReconciliationCase.payment_id == pid, ReconciliationCase.case_type == "UNCERTAIN_OUTCOME",
                ReconciliationCase.status.in_(["OPEN", "ESCALATED"])).with_for_update()):
            _close(session, case, "AUTO_RESOLVED", f"Provider evidence settled the payment as {ev.payload.get('status')}.",
                   "reconciliation-engine", {"event_id": str(ev.event_id), "provider_reference": ev.payload.get("provider_reference")})


# ───────────────────────── provider-statement reconciliation ─────────────────────────
def run_reconciliation(provider_id: str, *, trigger: str = "SCHEDULED", registry: ProviderRegistry | None = None,
                       actor: str = "reconciliation-engine", lookback_days: int = 7) -> dict:
    registry = registry or get_registry()
    with locks.job_lock(f"reconciliation:{provider_id}", ttl_seconds=600) as got:
        if not got:
            return {"skipped": True, "reason": "another reconciliation run for this provider is in progress"}
        now = events.utcnow()
        with session_scope() as s:
            run = ReconciliationRun(filename=f"{provider_id}-api-statement", provider_id=provider_id, trigger=trigger, status="RUNNING", started_at=now)
            s.add(run)
            s.flush()
            run_id = run.id
            events.emit(s, EventType.RECONCILIATION_STARTED, "reconciliation_run", str(run_id), {"run_id": run_id, "provider_id": provider_id})
        try:
            statement = registry.get(provider_id).list_transactions()
        except ProviderLookupError as exc:
            with session_scope() as s:
                run = s.get(ReconciliationRun, run_id)
                run.status, run.finished_at = "FAILED", events.utcnow()
                events.dead_letter(s, "RECONCILIATION", f"run-{run_id}", {"provider_id": provider_id}, str(exc)[:300], 1)
            return {"run_id": run_id, "status": "FAILED", "error": str(exc)}
        with session_scope() as s:
            result = _reconcile(s, run_id, provider_id, statement, registry, actor, now - dt.timedelta(days=lookback_days))
            run = s.get(ReconciliationRun, run_id)
            for k, v in result.items():
                setattr(run, k, v)
            run.status, run.finished_at = "COMPLETED", events.utcnow()
            events.emit(s, EventType.RECONCILIATION_COMPLETED, "reconciliation_run", str(run_id), {"run_id": run_id, "provider_id": provider_id, **result})
            record_audit(s, "RECONCILIATION_RUN_COMPLETED", "reconciliation_run", run_id, {"provider_id": provider_id, **result}, actor=actor)
        return {"run_id": run_id, "status": "COMPLETED", **result}


def _reconcile(s: Session, run_id: int, provider_id: str, statement: list[dict], registry: ProviderRegistry, actor: str,
               since: dt.datetime, allow_auto: bool = True) -> dict:
    pol = policy(s)
    counts = dict(total_rows=len(statement), matched_rows=0, missing_rows=0, mismatch_rows=0, duplicate_rows=0,
                  cases_opened=0, auto_resolved=0, escalated=0)
    by_payment: dict[str, list[dict]] = {}
    for rec in statement:
        by_payment.setdefault(rec["payment_id"], []).append(rec)
    seen_refs: dict[str, str] = {}

    def item(pid, rec, internal, result, details):
        s.add(ReconciliationItem(run_id=run_id, payment_id=pid, provider_reference=rec.get("provider_reference") if rec else None,
                                 internal_amount_paise=internal.amount_paise if internal else None,
                                 provider_amount_paise=rec.get("amount_paise") if rec else None,
                                 internal_status=internal.status if internal else None,
                                 provider_status=PROVIDER_TO_INTERNAL.get(rec["status"], rec["status"]) if rec else None,
                                 result=result, details=details))

    def escalate(case: ReconciliationCase, why: str):
        if case.status == "OPEN":
            case.status = "ESCALATED"
            _append(case, "ESCALATED", actor, why)
            counts["escalated"] += 1
            record_audit(s, "RECONCILIATION_CASE_ESCALATED", "reconciliation_case", case.case_id, {"reason": why}, actor=actor)

    for pid, recs in by_payment.items():
        payment = s.scalars(select(Payment).where(Payment.payment_id == pid)).first()
        successes = [r for r in recs if r["status"] == "SUCCESS"]
        rec = successes[-1] if successes else recs[-1]
        if len(successes) > 1:                            # same payment captured twice at the provider: money problem
            counts["duplicate_rows"] += len(successes) - 1
            case = open_case(s, payment=payment, payment_id=pid, case_type="DUPLICATE_RECORD", provider_id=provider_id, run_id=run_id,
                             provider_snapshot={"records": [{"provider_reference": r["provider_reference"], "amount_paise": r["amount_paise"]} for r in successes]},
                             note=f"Provider holds {len(successes)} successful captures for one payment.", actor=actor)
            counts["cases_opened"] += 1
            escalate(case, "possible double charge; requires human refund decision")
            item(pid, rec, payment, "DUPLICATE", f"{len(successes)} successful provider records")
            continue
        if payment is None:
            counts["missing_rows"] += 1
            case = open_case(s, payment=None, payment_id=pid, case_type="MISSING_INTERNAL", provider_id=provider_id, run_id=run_id,
                             provider_snapshot=_snap(rec), note="Provider has a transaction unknown to PayShield.", actor=actor)
            counts["cases_opened"] += 1
            escalate(case, "no internal record to compare")
            item(pid, rec, None, "MISSING_INTERNAL", "Provider statement contains a payment not found in PayShield.")
            continue
        ref = rec.get("provider_reference")
        if ref and ref in seen_refs and seen_refs[ref] != pid:
            counts["duplicate_rows"] += 1
            case = open_case(s, payment=payment, case_type="DUPLICATE_RECORD", provider_id=provider_id, run_id=run_id, provider_snapshot=_snap(rec),
                             note=f"Provider reference {ref} appears on payments {seen_refs[ref]} and {pid}.", actor=actor)
            counts["cases_opened"] += 1
            escalate(case, "provider reference reused")
        if ref:
            seen_refs[ref] = pid
        problems = _compare(payment, rec, pol)
        if not problems:
            counts["matched_rows"] += 1
            item(pid, rec, payment, "MATCHED", "Amount, currency, status, reference and settlement match.")
            continue
        counts["mismatch_rows"] += 1
        item(pid, rec, payment, "MISMATCH", "; ".join(p[1] for p in problems))
        for case_type, why in problems:
            case = open_case(s, payment=payment, case_type=case_type, provider_id=provider_id, run_id=run_id,
                             provider_snapshot=_snap(rec), note=why, actor=actor)
            counts["cases_opened"] += 1
            if allow_auto and case.status == "OPEN" and case_type == "STATUS_MISMATCH" and _try_auto_resolve(s, case, payment, rec, pol, registry, provider_id, actor):
                counts["auto_resolved"] += 1
            else:
                escalate(case, why)

    # internal captures the provider does not list
    internal_captured = s.scalars(select(Payment).where(Payment.provider_id == provider_id, Payment.status.in_(PaymentStatus.CAPTURED),
                                                         Payment.created_at >= since, Payment.provider_reference.not_like("LEGACY-%")))
    for p in internal_captured:
        if p.payment_id not in by_payment:
            counts["missing_rows"] += 1
            case = open_case(s, payment=p, case_type="MISSING_PROVIDER", provider_id=provider_id, run_id=run_id, provider_snapshot={},
                             note="Payment is captured internally but absent from the provider statement.", actor=actor)
            counts["cases_opened"] += 1
            escalate(case, "provider record missing")
            item(p.payment_id, None, p, "MISSING_PROVIDER", "Internal capture not found at provider.")
    return counts


def _snap(rec: dict) -> dict:
    return {k: rec.get(k) for k in ("status", "amount_paise", "currency", "provider_reference", "fee_paise", "settled_paise", "idempotency_key")}


def _compare(p: Payment, rec: dict, pol: dict) -> list[tuple[str, str]]:
    problems = []
    internal_status = p.status
    provider_status = PROVIDER_TO_INTERNAL.get(rec["status"], rec["status"])
    cap_equiv = {PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED, PaymentStatus.REFUND_PENDING, PaymentStatus.REFUNDED}
    status_ok = (internal_status == provider_status) or (provider_status == "SUCCEEDED" and internal_status in cap_equiv)
    if not status_ok:
        problems.append(("STATUS_MISMATCH", f"internal status {internal_status} but provider reports {provider_status}"))
    if abs(int(rec.get("amount_paise", p.amount_paise)) - p.amount_paise) > pol["amount_tolerance_paise"]:
        problems.append(("AMOUNT_MISMATCH", f"internal amount {p.amount_paise} vs provider {rec.get('amount_paise')}"))
    if rec.get("currency") and rec["currency"] != p.currency:
        problems.append(("CURRENCY_MISMATCH", f"internal currency {p.currency} vs provider {rec['currency']}"))
    if p.provider_reference and rec.get("provider_reference") and p.provider_reference != rec["provider_reference"] and not p.provider_reference.startswith("LEGACY-"):
        problems.append(("REFERENCE_MISMATCH", f"internal reference {p.provider_reference} vs provider {rec['provider_reference']}"))
    if provider_status == "SUCCEEDED" and rec.get("settled_paise") is not None and rec.get("fee_paise") is not None:
        expected = int(rec["amount_paise"]) - int(rec["fee_paise"])
        if abs(int(rec["settled_paise"]) - expected) > pol["settlement_fee_tolerance_paise"]:
            problems.append(("SETTLEMENT_MISMATCH", f"provider settled {rec['settled_paise']} but amount-fee is {expected}"))
    return problems


def _try_auto_resolve(s: Session, case: ReconciliationCase, p: Payment, rec: dict, pol: dict, registry: ProviderRegistry,
                      provider_id: str, actor: str) -> bool:
    """Auto-resolve only: unsettled internal state + provider terminal state, confirmed by a FRESH provider lookup
    (not just the statement), with matching amount/currency, and permitted by policy."""
    provider_status = PROVIDER_TO_INTERNAL.get(rec["status"], rec["status"])
    if p.status not in UNSETTLED or provider_status not in ("SUCCEEDED", "FAILED"):
        return False
    if provider_status == "SUCCEEDED" and not pol["auto_resolve_pending_to_succeeded"]:
        return False
    if provider_status == "FAILED" and not pol["auto_resolve_pending_to_failed"]:
        return False
    if int(rec.get("amount_paise", -1)) != p.amount_paise or (rec.get("currency") or p.currency) != p.currency:
        return False
    try:
        fresh = registry.get(provider_id).lookup(p.payment_id)
    except ProviderLookupError:
        return False
    if fresh is None or PROVIDER_TO_INTERNAL.get(fresh.status) != provider_status or fresh.amount_paise != p.amount_paise:
        return False
    evidence = {"lookup_status": fresh.status, "provider_reference": fresh.provider_reference, "statement_status": rec["status"]}
    locked = payments.lock_payment(s, p.payment_id)
    if locked.status not in UNSETTLED:
        return False
    if provider_status == "SUCCEEDED":
        if not fresh.provider_reference:
            return False
        locked.provider_reference, locked.provider_id, locked.failure_code = fresh.provider_reference, provider_id, None
        payments.change_status(s, locked, PaymentStatus.SUCCEEDED, actor=actor, data={"resolved_by": "reconciliation", "case_id": case.case_id})
    else:
        locked.failure_code = fresh.failure_code or "PROVIDER_REJECTION"
        payments.change_status(s, locked, PaymentStatus.FAILED, actor=actor, data={"resolved_by": "reconciliation", "case_id": case.case_id})
    _close(s, case, "AUTO_RESOLVED", f"Provider confirmed {provider_status} via direct lookup; policy permits automatic resolution.", actor, evidence)
    return True


# ───────────────────────── v1 CSV import (kept) ─────────────────────────
def import_csv(session: Session, raw: str, filename: str, actor: str) -> dict:
    reader = csv.DictReader(io.StringIO(raw))
    required = {"payment_id", "amount_paise", "status"}
    if not reader.fieldnames or not required.issubset({x.strip() for x in reader.fieldnames}):
        raise ValueError("CSV headers must include payment_id,amount_paise,status")
    rows = list(reader)
    if len(rows) > 10000:
        raise ValueError("Maximum 10,000 statement rows per import")
    statement = []
    for line, row in enumerate(rows, start=2):
        try:
            pid, amount = (row.get("payment_id") or "").strip(), int((row.get("amount_paise") or "").strip())
        except ValueError:
            raise ValueError(f"Invalid payment_id, amount_paise or status on CSV line {line}")
        st = (row.get("status") or "").strip().upper()
        if not pid or amount <= 0 or st not in {"SUCCESS", "SUCCEEDED", "FAILED", "PENDING", "REFUNDED"}:
            raise ValueError(f"Invalid payment_id, amount_paise or status on CSV line {line}")
        statement.append({"payment_id": pid, "amount_paise": amount, "status": "SUCCESS" if st == "SUCCEEDED" else st,
                          "provider_reference": (row.get("provider_reference") or "").strip() or None})
    run = ReconciliationRun(filename=filename, provider_id=None, trigger="CSV_IMPORT", status="RUNNING", started_at=events.utcnow())
    session.add(run)
    session.flush()
    result = _reconcile(session, run.id, "csv", statement, ProviderRegistry(), actor, events.utcnow() - dt.timedelta(days=36500), allow_auto=False)
    # CSV rows carry no independent provider evidence -> nothing is auto-resolved from a bare file
    for k, v in result.items():
        setattr(run, k, v)
    run.status, run.finished_at = "COMPLETED", events.utcnow()
    record_audit(session, "RECONCILIATION_IMPORTED", "reconciliation_run", run.id,
                 {"filename": filename, "total_rows": result["total_rows"], "matched": result["matched_rows"],
                  "missing": result["missing_rows"], "mismatched": result["mismatch_rows"]}, actor=actor)
    return {"run_id": run.id, "total_rows": result["total_rows"], "matched": result["matched_rows"],
            "missing": result["missing_rows"], "mismatched": result["mismatch_rows"], "cases_opened": result["cases_opened"]}


def resolve_case(session: Session, case_id: str, *, resolution: str, actor: str, dismiss: bool = False) -> ReconciliationCase:
    case = session.scalars(select(ReconciliationCase).where(ReconciliationCase.case_id == case_id).with_for_update()).first()
    if case is None:
        raise KeyError(case_id)
    if case.status not in ("OPEN", "ESCALATED"):
        raise ValueError(f"case is already {case.status}")
    _close(session, case, "DISMISSED" if dismiss else "RESOLVED", resolution, actor)
    return case
