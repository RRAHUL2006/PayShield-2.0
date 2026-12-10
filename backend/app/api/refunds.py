from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.common import clamp_limit, not_found, row
from app.db import get_session
from app.dispatch import get_dispatcher
from app.models import ApprovalRequest, Refund
from app.security import Principal, get_principal, require
from app.services import approvals, config_changes, payments as pay_svc, refunds as refund_svc
from app.services.audit import record_audit

router = APIRouter(tags=["refunds & approvals"])


class RefundIn(BaseModel):
    amount_paise: int | None = Field(default=None, gt=0, description="Omit for a full refund of the remaining balance")
    reason: str = Field(default="customer_request", max_length=300)


@router.post("/payments/{payment_id}/refunds", status_code=202)
def request_refund(payment_id: str, body: RefundIn, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
                   session: Session = Depends(get_session), p: Principal = Depends(require("refunds:request"))):
    """Creates a refund REQUEST and an approval. No money moves until a human with refund authority approves it."""
    try:
        pay = pay_svc.get_payment(session, payment_id)
        amount = body.amount_paise
        if amount is None:
            amount = pay.amount_paise - refund_svc.reserved_paise(session, payment_id)
        refund, ap, replayed = refund_svc.request_refund(session, payment_id, amount, reason=body.reason, requested_by=p.email,
                                                         idempotency_key=idempotency_key)
    except pay_svc.PaymentNotFound:
        raise not_found("Payment")
    except refund_svc.RefundRejected as exc:
        raise HTTPException(status_code=409 if exc.code == "PAYMENT_NOT_REFUNDABLE" else 422, detail=exc.message)
    except refund_svc.RefundIdempotencyConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"refund_id": refund.refund_id, "status": refund.status, "amount_paise": refund.amount_paise, "approval_request_id": ap.request_id,
            "replayed": replayed, "message": "Refund requested. It will execute only after a human approver approves it."}


@router.get("/refunds")
def list_refunds(status: str | None = None, payment_id: str | None = None, limit: int = Query(default=100, ge=1, le=500),
                 session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    q = select(Refund)
    if status:
        q = q.where(Refund.status == status)
    if payment_id:
        q = q.where(Refund.payment_id == payment_id)
    return [row(r, exclude=("request_fingerprint",)) for r in session.scalars(q.order_by(Refund.id.desc()).limit(clamp_limit(limit, 500)))]


@router.get("/refunds/{refund_id}")
def get_refund(refund_id: str, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    r = session.scalars(select(Refund).where(Refund.refund_id == refund_id)).first()
    if not r:
        raise not_found("Refund")
    ap = session.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == r.approval_request_id)).first()
    from app.models import RefundAttempt
    attempts = session.scalars(select(RefundAttempt).where(RefundAttempt.refund_id == refund_id).order_by(RefundAttempt.attempt_number)).all()
    return {**row(r, exclude=("request_fingerprint",)), "approval": row(ap) if ap else None, "attempts": [row(a) for a in attempts]}


# ───────────────────────── approvals ─────────────────────────
@router.get("/approvals")
def list_approvals(status: str | None = None, kind: str | None = None, limit: int = Query(default=100, ge=1, le=500),
                   session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    approvals.expire_due(session)
    q = select(ApprovalRequest)
    if status:
        q = q.where(ApprovalRequest.status == status)
    if kind:
        q = q.where(ApprovalRequest.kind == kind)
    return [row(a) for a in session.scalars(q.order_by(ApprovalRequest.requested_at.desc()).limit(clamp_limit(limit, 500)))]


@router.get("/approvals/{request_id}")
def get_approval(request_id: str, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    a = session.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == request_id)).first()
    if not a:
        raise not_found("Approval request")
    return row(a)


class DecisionIn(BaseModel):
    notes: str | None = Field(default=None, max_length=1000)
    reason: str | None = Field(default=None, max_length=1000, description="Required when rejecting")


def _decide(request_id: str, approve: bool, body: DecisionIn, session: Session, p: Principal):
    permission = "refunds:approve"
    from app.security import can
    if not can(p, permission):
        raise HTTPException(status_code=403, detail=f"Role {p.role} cannot decide approvals")
    try:
        req = approvals.decide(session, request_id, approve=approve, reviewer_id=p.user_id, reviewer_email=p.email, reviewer_role=p.role,
                               notes=body.notes, rejection_reason=body.reason, reviewer_limit_paise=p.approval_limit_paise)
    except approvals.ApprovalNotFound:
        raise not_found("Approval request")
    except approvals.AlreadyDecided as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except approvals.ApprovalExpired as exc:
        session.commit()                                # persist the expiry
        raise HTTPException(status_code=410, detail=str(exc))
    except approvals.ApprovalForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except approvals.ApprovalError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    out = row(req)
    kind, entity = req.kind, req.entity_id
    session.commit()                                    # approval is durable BEFORE any money-moving work is dispatched
    if approve and kind == "REFUND":
        refund_svc.dispatch_approved(entity)
    get_dispatcher().relay_outbox()
    return out


@router.post("/approvals/{request_id}/approve")
def approve(request_id: str, body: DecisionIn | None = None, session: Session = Depends(get_session), p: Principal = Depends(get_principal)):
    return _decide(request_id, True, body or DecisionIn(), session, p)


@router.post("/approvals/{request_id}/reject")
def reject(request_id: str, body: DecisionIn, session: Session = Depends(get_session), p: Principal = Depends(get_principal)):
    return _decide(request_id, False, body, session, p)


class RoutingProposalIn(BaseModel):
    strategy: str = Field(pattern="^(reliability|speed|cost|balanced|adaptive)$")
    weights: dict[str, float] | None = None
    reason: str = Field(default="", max_length=300)


@router.post("/config/routing-policy/proposals", status_code=202)
def propose_routing(body: RoutingProposalIn, session: Session = Depends(get_session), p: Principal = Depends(require("config:propose"))):
    try:
        ap = config_changes.propose_routing_policy(session, strategy=body.strategy, weights=body.weights, requested_by=p.email, reason=body.reason)
    except config_changes.InvalidConfig as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"approval_request_id": ap.request_id, "status": ap.status, "message": "A human approver must approve this routing change before it takes effect."}
