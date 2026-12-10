"""Human-in-the-loop approvals. Financial authorisation is ALWAYS a human decision recorded here; no agent or code path
can mark a request approved. A decision is atomic (row lock), single-use, expiring, four-eyes and bound to the exact
parameters that were requested (params_hash)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.constants import ApprovalKind, ApprovalStatus, EventType, RefundStatus, Role
from app.models import ApprovalRequest, Refund, SystemSetting
from app.services import events
from app.services.audit import record_audit


_UNSET = object()


class ApprovalError(Exception):
    pass


class AlreadyDecided(ApprovalError):
    pass


class ApprovalExpired(ApprovalError):
    pass


class ApprovalForbidden(ApprovalError):
    pass


class ApprovalNotFound(ApprovalError):
    pass


def hash_params(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def policy(session: Session) -> dict:
    row = session.get(SystemSetting, "approvals.policy")
    return {"ttl_minutes": 1440, "refund_requires_approval": True, "four_eyes": True, "approver_limit_paise": None, **(row.value if row else {})}


def create_request(session: Session, *, kind: str, entity_type: str, entity_id: str, params: dict, amount_paise: int | None,
                   requested_by: str, scope: str, workflow_thread_id: str | None = None, now: dt.datetime | None = None) -> ApprovalRequest:
    now = now or events.utcnow()
    pol = policy(session)
    req = ApprovalRequest(request_id="APR-" + uuid.uuid4().hex[:12].upper(), kind=kind, entity_type=entity_type, entity_id=entity_id,
                          params=params, params_hash=hash_params(params), amount_paise=amount_paise, required_role=Role.APPROVER,
                          authorization_scope=scope, requested_by=requested_by, requested_at=now,
                          expires_at=now + dt.timedelta(minutes=pol["ttl_minutes"]), workflow_thread_id=workflow_thread_id)
    session.add(req)
    session.flush()
    record_audit(session, "APPROVAL_REQUESTED", "approval_request", req.request_id,
                 {"kind": kind, "entity": f"{entity_type}:{entity_id}", "amount_paise": amount_paise, "scope": scope}, actor=requested_by)
    return req


def decide(session: Session, request_id: str, *, approve: bool, reviewer_id: int | None, reviewer_email: str, reviewer_role: str,
           notes: str | None = None, rejection_reason: str | None = None, now: dt.datetime | None = None,
           reviewer_limit_paise=_UNSET) -> ApprovalRequest:
    """Atomically approve/reject. Exactly one concurrent decider can win (SELECT ... FOR UPDATE + status check)."""
    now = now or events.utcnow()
    req = session.scalars(select(ApprovalRequest).where(ApprovalRequest.request_id == request_id).with_for_update()).first()
    if req is None:
        raise ApprovalNotFound(request_id)
    if req.status != ApprovalStatus.PENDING:
        raise AlreadyDecided(f"request is already {req.status}")
    if req.expires_at <= now:
        _expire(session, req, now)
        raise ApprovalExpired("approval window has passed; request a new one")
    pol = policy(session)
    if reviewer_role not in (Role.APPROVER, Role.ADMIN):
        raise ApprovalForbidden("only APPROVER or ADMIN roles may decide approvals")
    if pol["four_eyes"] and reviewer_email.lower() == req.requested_by.lower():
        raise ApprovalForbidden("four-eyes rule: the requester cannot approve their own request")
    limit = pol.get("approver_limit_paise")
    if approve and limit and req.amount_paise and req.amount_paise > limit and reviewer_role != Role.ADMIN:
        raise ApprovalForbidden("amount exceeds the approver limit; an ADMIN must decide")
    if approve and reviewer_limit_paise is not _UNSET and reviewer_role != Role.ADMIN and req.amount_paise:
        # per-user limit: NULL means "may not approve money movement"; ADMIN is unlimited
        if reviewer_limit_paise is None or req.amount_paise > reviewer_limit_paise:
            raise ApprovalForbidden("amount exceeds this approver's personal limit")
    if not approve and not (rejection_reason or "").strip():
        raise ApprovalError("a rejection requires a reason")
    req.status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
    req.reviewer_id, req.reviewer_email, req.reviewed_at = reviewer_id, reviewer_email, now
    req.decision_notes, req.rejection_reason = notes, None if approve else rejection_reason
    record_audit(session, "APPROVAL_APPROVED" if approve else "APPROVAL_REJECTED", "approval_request", req.request_id,
                 {"entity": f"{req.entity_type}:{req.entity_id}", "amount_paise": req.amount_paise, "notes": notes,
                  "reason": rejection_reason}, actor=reviewer_email, role=reviewer_role)
    if req.kind == ApprovalKind.REFUND:
        _apply_refund_decision(session, req, approve)
    elif req.kind == ApprovalKind.CONFIG_CHANGE and approve:
        from app.services import config_changes
        config_changes.apply(session, req, actor=reviewer_email)
    return req


def _apply_refund_decision(session: Session, req: ApprovalRequest, approve: bool) -> None:
    refund = session.scalars(select(Refund).where(Refund.refund_id == req.entity_id).with_for_update()).first()
    if refund is None or refund.status != RefundStatus.PENDING_APPROVAL:
        return
    if approve:
        refund.status = RefundStatus.APPROVED
        events.emit(session, EventType.REFUND_APPROVED, "refund", refund.refund_id,
                    {"refund_id": refund.refund_id, "payment_id": refund.payment_id, "amount_paise": refund.amount_paise},
                    dedupe_key=f"refund-approved:{refund.refund_id}")
    else:
        refund.status, refund.failure_reason = RefundStatus.REJECTED, req.rejection_reason
        events.emit(session, EventType.REFUND_REJECTED, "refund", refund.refund_id,
                    {"refund_id": refund.refund_id, "payment_id": refund.payment_id, "amount_paise": refund.amount_paise},
                    dedupe_key=f"refund-rejected:{refund.refund_id}")
    refund.updated_at = events.utcnow()


def _expire(session: Session, req: ApprovalRequest, now: dt.datetime) -> None:
    req.status = ApprovalStatus.EXPIRED
    events.emit(session, EventType.APPROVAL_EXPIRED, "approval_request", req.request_id,
                {"request_id": req.request_id, "kind": req.kind}, dedupe_key=f"approval-expired:{req.request_id}")
    record_audit(session, "APPROVAL_EXPIRED", "approval_request", req.request_id, {"entity": f"{req.entity_type}:{req.entity_id}"}, actor="system")
    if req.kind == ApprovalKind.REFUND:
        refund = session.scalars(select(Refund).where(Refund.refund_id == req.entity_id).with_for_update()).first()
        if refund and refund.status == RefundStatus.PENDING_APPROVAL:
            refund.status, refund.updated_at = RefundStatus.EXPIRED, now          # frees the reserved amount


def expire_due(session: Session, now: dt.datetime | None = None) -> int:
    now = now or events.utcnow()
    due = session.scalars(select(ApprovalRequest).where(ApprovalRequest.status == ApprovalStatus.PENDING,
                                                        ApprovalRequest.expires_at <= now).with_for_update(skip_locked=True)).all()
    for req in due:
        _expire(session, req, now)
    return len(due)


def assert_executable(req: ApprovalRequest, params: dict, now: dt.datetime | None = None) -> None:
    """Called immediately before a financial action runs: approved, not already used, and parameters unchanged."""
    if req.status != ApprovalStatus.APPROVED:
        raise ApprovalError(f"approval is {req.status}, not APPROVED")
    if req.execution_status not in ("NOT_STARTED", "EXECUTING"):
        raise ApprovalError(f"approval already {req.execution_status}")
    if hash_params(params) != req.params_hash:
        raise ApprovalError("parameters differ from what was approved (params_hash mismatch)")
