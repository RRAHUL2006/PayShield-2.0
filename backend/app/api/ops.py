"""Reconciliation, risk, analytics, audit."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.common import clamp_limit, not_found, row
from app.db import get_session
from app.models import AuditLog, Provider, ReconciliationCase, ReconciliationItem, ReconciliationRun
from app.security import Principal, require
from app.services import analytics, reconciliation, risk

router = APIRouter(tags=["operations"])


@router.get("/analytics/summary")
def analytics_summary(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    return analytics.summary(session)


@router.get("/analytics/providers")
def analytics_providers(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    return analytics.provider_performance(session)


@router.get("/audit-logs")
def audit_logs(limit: int = Query(default=100, ge=1, le=500), action: str | None = None, entity_type: str | None = None,
               session: Session = Depends(get_session), _: Principal = Depends(require("audit:read"))):
    q = select(AuditLog)
    if action:
        q = q.where(AuditLog.action == action)
    if entity_type:
        q = q.where(AuditLog.entity_type == entity_type)
    return [row(a) for a in session.scalars(q.order_by(AuditLog.id.desc()).limit(clamp_limit(limit, 500)))]


# ───────────────────────── reconciliation ─────────────────────────
class ReconRunIn(BaseModel):
    provider_id: str = Field(min_length=1, max_length=20)


@router.post("/reconciliation/run")
def run_recon(body: ReconRunIn, session: Session = Depends(get_session), p: Principal = Depends(require("reconciliation:run"))):
    if not session.get(Provider, body.provider_id):
        raise not_found("Provider")
    session.commit()
    return reconciliation.run_reconciliation(body.provider_id, trigger="MANUAL", actor=p.email)


class CsvIn(BaseModel):
    filename: str = Field(default="statement.csv", max_length=200)
    csv: str = Field(min_length=1, max_length=2_000_000)


@router.post("/reconciliation/import")
def import_recon(body: CsvIn, session: Session = Depends(get_session), p: Principal = Depends(require("reconciliation:run"))):
    try:
        return reconciliation.import_csv(session, body.csv, body.filename, p.email)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/reconciliation/runs")
def recon_runs(limit: int = Query(default=50, ge=1, le=200), session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    return [row(r) for r in session.scalars(select(ReconciliationRun).order_by(ReconciliationRun.id.desc()).limit(limit))]


@router.get("/reconciliation/runs/{run_id}")
def recon_run(run_id: int, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    r = session.get(ReconciliationRun, run_id)
    if not r:
        raise not_found("Reconciliation run")
    items = session.scalars(select(ReconciliationItem).where(ReconciliationItem.run_id == run_id).order_by(ReconciliationItem.id)).all()
    return {"run": row(r), "items": [row(i) for i in items]}


@router.get("/reconciliation/cases")
def recon_cases(status: str | None = None, case_type: str | None = None, limit: int = Query(default=100, ge=1, le=500),
                session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    q = select(ReconciliationCase)
    if status:
        q = q.where(ReconciliationCase.status == status)
    if case_type:
        q = q.where(ReconciliationCase.case_type == case_type)
    return [row(c) for c in session.scalars(q.order_by(ReconciliationCase.id.desc()).limit(limit))]


@router.get("/reconciliation/cases/{case_id}")
def recon_case(case_id: str, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    c = session.scalars(select(ReconciliationCase).where(ReconciliationCase.case_id == case_id)).first()
    if not c:
        raise not_found("Case")
    return row(c)


class ResolveIn(BaseModel):
    resolution: str = Field(min_length=3, max_length=1000)
    dismiss: bool = False


@router.post("/reconciliation/cases/{case_id}/resolve")
def resolve_case(case_id: str, body: ResolveIn, session: Session = Depends(get_session), p: Principal = Depends(require("reconciliation:resolve"))):
    try:
        return row(reconciliation.resolve_case(session, case_id, resolution=body.resolution, actor=p.email, dismiss=body.dismiss))
    except KeyError:
        raise not_found("Case")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


# ───────────────────────── risk ─────────────────────────
@router.post("/risk/assess")
def assess(session: Session = Depends(get_session), p: Principal = Depends(require("reconciliation:run"))):
    risk.assess_recent(session, actor=p.email)
    return risk.list_assessments(session)


@router.get("/risk/assessments")
def assessments(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    return risk.list_assessments(session)
