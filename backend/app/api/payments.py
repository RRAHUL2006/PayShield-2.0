from __future__ import annotations

import csv
import io

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.api.common import clamp_limit, not_found, row
from app.config import get_settings
from app.constants import PaymentStatus
from app.db import get_session
from app.engine import InvalidTransition
from app.dispatch import get_dispatcher
from app.models import (ApprovalRequest, FailureReason, Payment, PaymentAttempt, PaymentEvent, Refund, RetryAttempt)
from app.security import Principal, require
from app.services import orchestrator, payments as pay_svc
from app.services.audit import record_audit

router = APIRouter(tags=["payments"])
METHODS = "^(UPI|Card|Net Banking|Wallet)$"
STRATEGIES = "^(reliability|speed|cost|balanced|adaptive)$"


class CreatePayment(BaseModel):
    customer_name: str = Field(min_length=1, max_length=120)
    customer_email: EmailStr
    amount_paise: int = Field(gt=0, le=100_000_000)
    currency: str = Field(default="INR", pattern="^(INR|USD|EUR)$")
    method: str = Field(pattern=METHODS)
    routing_strategy: str | None = Field(default=None, pattern=STRATEGIES)
    sandbox_scenario: str | None = Field(default=None, max_length=40, pattern="^[A-Z_]+$")


def _payment_out(p: Payment) -> dict:
    d = row(p, exclude=("request_fingerprint", "extra"))
    d["provider_name"] = None
    return d


@router.get("/payments")
def list_payments(status: str | None = None, method: str | None = None, search: str | None = None, provider_id: str | None = None,
                  limit: int = Query(default=200, ge=1, le=1000), offset: int = Query(default=0, ge=0),
                  session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    q = select(Payment)
    if status:
        q = q.where(Payment.status == ("SUCCEEDED" if status == "SUCCESS" else status))        # accept the v1 spelling
    if method:
        q = q.where(Payment.method == method)
    if provider_id:
        q = q.where(Payment.provider_id == provider_id)
    if search:
        like = f"%{search}%"
        q = q.where(or_(Payment.payment_id.ilike(like), Payment.customer_name.ilike(like), Payment.customer_email.ilike(like)))
    rows = session.scalars(q.order_by(Payment.created_at.desc()).limit(clamp_limit(limit)).offset(offset)).all()
    return [_payment_out(p) for p in rows]


@router.get("/payments/export.csv")
def export_csv(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["payment_id", "customer_name", "customer_email", "amount_paise", "currency", "method", "status", "provider_id", "created_at"])
    for p in session.scalars(select(Payment).order_by(Payment.created_at.desc()).limit(50_000)):
        w.writerow([_csv_safe(x) for x in (p.payment_id, p.customer_name, p.customer_email, p.amount_paise, p.currency, p.method,
                                           p.status, p.provider_id or "", p.created_at.isoformat())])
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=payshield-transactions.csv"})


def _csv_safe(v):
    """Neutralise spreadsheet formula injection in exported text."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


@router.post("/payments", status_code=201)
def create_payment(body: CreatePayment, response: Response, idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
                   session: Session = Depends(get_session), principal: Principal = Depends(require("payments:create"))):
    cfg = get_settings()
    if body.sandbox_scenario and not cfg.sandbox_mode:
        raise HTTPException(status_code=403, detail="sandbox_scenario is only available when SANDBOX_MODE is enabled")
    try:
        p, replayed = pay_svc.create_payment(session, customer_name=body.customer_name, customer_email=body.customer_email,
                                             amount_paise=body.amount_paise, currency=body.currency, method=body.method,
                                             idempotency_key=idempotency_key, actor=principal.email,
                                             sandbox_scenario=body.sandbox_scenario, strategy=body.routing_strategy)
    except pay_svc.ValidationFailed as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except pay_svc.IdempotencyConflict:
        raise HTTPException(status_code=409, detail="Idempotency key was already used with different request details")
    out = {**_payment_out(p), "replayed": replayed}
    if replayed:
        response.status_code = 200
    else:
        session.commit()                       # the worker must see the row before it is dispatched
        get_dispatcher().process(p.payment_id)
        get_dispatcher().relay_outbox()
    return out


@router.get("/payments/{payment_id}")
def get_payment(payment_id: str, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    p = session.scalars(select(Payment).where(Payment.payment_id == payment_id)).first()
    if not p:
        raise not_found("Payment")
    events = session.scalars(select(PaymentEvent).where(PaymentEvent.payment_id == payment_id).order_by(PaymentEvent.id.desc())).all()
    attempts = session.scalars(select(PaymentAttempt).where(PaymentAttempt.payment_id == payment_id).order_by(PaymentAttempt.attempt_number)).all()
    failure = session.scalars(select(FailureReason).where(FailureReason.payment_id == payment_id).order_by(FailureReason.id.desc())).first()
    refunds = session.scalars(select(Refund).where(Refund.payment_id == payment_id).order_by(Refund.id)).all()
    return {**_payment_out(p), "events": [row(e) for e in events], "attempts": [row(a, exclude=("idempotency_key",)) | {"idempotency_key": a.idempotency_key} for a in attempts],
            "failure_reason": row(failure) if failure else None, "refunds": [row(r, exclude=("request_fingerprint",)) for r in refunds]}


class SimulateIn(BaseModel):
    outcome: str = Field(pattern="^(SUCCESS|FAILED)$")
    failure_code: str = Field(default="BANK_DECLINED", pattern="^[A-Z_]{3,40}$")
    scenario: str | None = Field(default=None, pattern="^[A-Z_]{3,40}$")


@router.post("/payments/{payment_id}/simulate")
def simulate(payment_id: str, body: SimulateIn | None = None, outcome: str | None = Query(default=None, pattern="^(SUCCESS|FAILED)$"),
             session: Session = Depends(get_session), principal: Principal = Depends(require("payments:create"))):
    """Sandbox only: dictate the provider's answer for this payment and run it now (v1 /simulate contract)."""
    if not get_settings().sandbox_mode:
        raise HTTPException(status_code=403, detail="Simulation is disabled outside SANDBOX_MODE")
    body = body or SimulateIn(outcome=outcome or "SUCCESS")
    p = session.scalars(select(Payment).where(Payment.payment_id == payment_id).with_for_update()).first()
    if not p:
        raise not_found("Payment")
    if p.status not in (PaymentStatus.VALIDATED, PaymentStatus.PENDING):
        raise HTTPException(status_code=409, detail="Only payments waiting to be processed can be simulated")
    p.extra = {**(p.extra or {}), "forced_outcome": body.outcome, "forced_failure_code": body.failure_code}
    if body.scenario:
        p.sandbox_scenario = body.scenario
    record_audit(session, "PAYMENT_SIMULATED", "payment", payment_id, {"outcome": body.outcome}, actor=principal.email, role=principal.role)
    session.commit()
    status = orchestrator.process_payment(payment_id, force=True)
    return {"payment_id": payment_id, "status": status}


class RetryIn(BaseModel):
    reason: str = Field(default="merchant_requested", max_length=120)


@router.post("/payments/{payment_id}/retry")
def retry(payment_id: str, body: RetryIn, idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
          session: Session = Depends(get_session), principal: Principal = Depends(require("payments:retry"))):
    try:
        result = orchestrator.manual_retry(session, payment_id, idempotency_key=idempotency_key, reason=body.reason, actor=principal.email)
    except pay_svc.PaymentNotFound:
        raise not_found("Payment")
    except (pay_svc.ValidationFailed, InvalidTransition) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not result.get("replayed"):
        session.commit()
        get_dispatcher().process(payment_id)
    return result


@router.get("/payments/{payment_id}/retries")
def retries(payment_id: str, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    if not session.scalars(select(Payment.id).where(Payment.payment_id == payment_id)).first():
        raise not_found("Payment")
    return [row(r) for r in session.scalars(select(RetryAttempt).where(RetryAttempt.payment_id == payment_id).order_by(RetryAttempt.attempt_number))]
