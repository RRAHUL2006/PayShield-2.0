from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.common import not_found, row
from app.db import get_session
from app.models import CircuitBreakerState, Provider, RoutingPolicy, SystemSetting
from app.providers import get_registry
from app.security import Principal, require
from app.services import analytics, circuit_breaker, events, routing
from app.services.audit import record_audit

router = APIRouter(tags=["providers & routing"])


@router.get("/providers")
def list_providers(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    perf = {p["provider_id"]: p for p in analytics.provider_performance(session)}
    out = []
    for pr in session.scalars(select(Provider).order_by(Provider.provider_id)):
        stats = routing.compute_stats(session, pr, True)
        out.append({**row(pr), "target_success_rate": float(pr.target_success_rate), "circuit": circuit_breaker.snapshot(session, pr.provider_id),
                    "observed": perf.get(pr.provider_id), "routing_success_rate": round(stats.success_rate, 2),
                    "routing_latency_ms": round(stats.latency_ms, 1), "trend_delta": round(stats.trend_delta, 2)})
    return out


@router.get("/providers/{provider_id}/health")
def provider_health(provider_id: str, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    if not session.get(Provider, provider_id):
        raise not_found("Provider")
    try:
        return get_registry().get(provider_id).health()
    except Exception as exc:  # noqa: BLE001
        return {"status": "unreachable", "error": str(exc)[:200]}


class ProviderPatch(BaseModel):
    enabled: bool


@router.patch("/providers/{provider_id}")
def patch_provider(provider_id: str, body: ProviderPatch, session: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    pr = session.get(Provider, provider_id)
    if not pr:
        raise not_found("Provider")
    pr.enabled, pr.updated_at = body.enabled, events.utcnow()
    record_audit(session, "PROVIDER_ENABLED" if body.enabled else "PROVIDER_DISABLED", "provider", provider_id, {}, actor=p.email, role=p.role)
    return {"provider_id": provider_id, "enabled": pr.enabled}


@router.post("/providers/{provider_id}/circuit/reset")
def reset_circuit(provider_id: str, session: Session = Depends(get_session), p: Principal = Depends(require("admin"))):
    st = session.get(CircuitBreakerState, provider_id)
    if not st:
        raise not_found("Provider")
    st.state, st.consecutive_failures, st.opened_at, st.half_open_in_flight = "CLOSED", 0, None, 0
    record_audit(session, "CIRCUIT_MANUALLY_RESET", "provider", provider_id, {}, actor=p.email, role=p.role)
    return circuit_breaker.snapshot(session, provider_id)


@router.get("/routing/recommendation")
def recommendation(strategy: str | None = Query(default=None, pattern="^(reliability|speed|cost|balanced|adaptive)$"),
                   amount_paise: int = Query(default=10_000, gt=0), currency: str = Query(default="INR", pattern="^(INR|USD|EUR)$"),
                   method: str = Query(default="UPI", pattern="^(UPI|Card|Net Banking|Wallet)$"),
                   session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    try:
        d = routing.select_provider(session, amount_paise=amount_paise, currency=currency, method=method, strategy=strategy)
    except routing.NoProviderAvailable as exc:
        raise HTTPException(status_code=503, detail={"message": "no eligible provider", "excluded": exc.excluded})
    top = d["ranking"][0]
    return {**d, "recommended_provider": {"provider_id": top["provider_id"], "name": top.get("name"), **{k: top[k] for k in top if k not in ("provider_id", "name")}}}


@router.get("/routing/policy")
def get_policy(session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    active = session.scalars(select(RoutingPolicy).where(RoutingPolicy.active.is_(True))).first()
    history = session.scalars(select(RoutingPolicy).order_by(RoutingPolicy.version.desc()).limit(20)).all()
    return {"active": row(active) if active else None, "history": [row(h) for h in history],
            "note": "Policy changes require a human-approved request (POST /config/routing-policy/proposals)."}


@router.get("/settings")
def get_settings_view(session: Session = Depends(get_session), _: Principal = Depends(require("audit:read"))):
    return {s.key: s.value for s in session.scalars(select(SystemSetting))}
