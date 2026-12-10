from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.common import clamp_limit, not_found, row
from app.db import get_session
from app.models import TrafficSimulationRun
from app.security import Principal, require
from app.services import traffic_sim
from app.services.audit import record_audit

router = APIRouter(tags=["simulator"])


class SimIn(BaseModel):
    count: int = Field(default=100, ge=1, le=100000)
    concurrency: int = Field(default=8, ge=1, le=64)
    amount_paise: int = Field(default=50_000, ge=1, le=10_000_000_000)
    routing_strategy: str | None = None
    scenario_mix: dict[str, float] | None = None
    methods: list[str] | None = None
    seed: int | None = None


@router.get("/simulator/scenarios")
def scenarios(_: Principal = Depends(require("payments:read"))):
    return {"scenarios": traffic_sim.SCENARIOS, "default_mix": traffic_sim.DEFAULT_MIX}


@router.post("/simulator/run")
def run(body: SimIn, session: Session = Depends(get_session), p: Principal = Depends(require("simulator:run"))):
    try:
        out = traffic_sim.run_simulation(body.model_dump(exclude_none=True), actor=p.email)
    except traffic_sim.SimulationRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    record_audit(session, "SIMULATION_RUN", "simulation", str(out["run_id"]), {"count": out["report"]["total"], "success_rate": out["report"]["success_rate"]},
                 actor=p.email, role=p.role)
    return out


@router.get("/simulator/runs")
def runs(limit: int = 20, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    rows = session.scalars(select(TrafficSimulationRun).order_by(TrafficSimulationRun.id.desc()).limit(clamp_limit(limit, 100))).all()
    return [{**row(r, exclude=("results", "report", "config")), "summary": {k: (r.report or {}).get(k) for k in ("success_rate", "latency_ms", "throughput_per_second")}} for r in rows]


def _get(session, run_id: int) -> TrafficSimulationRun:
    r = session.get(TrafficSimulationRun, run_id)
    if r is None:
        raise not_found("simulation run")
    return r


@router.get("/simulator/runs/{run_id}")
def run_detail(run_id: int, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    r = _get(session, run_id)
    return {**row(r, exclude=("results",)), "sample_results": (r.results or [])[:50]}


@router.get("/simulator/runs/{run_id}/report.json")
def report_json(run_id: int, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    r = _get(session, run_id)
    return Response(content=__import__("json").dumps({"run_id": r.id, "report": r.report, "results": r.results}, default=str), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="simulation-{r.id}.json"'})


@router.get("/simulator/runs/{run_id}/report.csv")
def report_csv(run_id: int, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    r = _get(session, run_id)
    return Response(content=traffic_sim.to_csv(r.results or []), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="simulation-{r.id}.csv"'})


# ───────────── v1 compatibility: /traffic-simulator/run and /traffic-simulator/runs (also reachable under /api) ─────────────
class LegacySimIn(BaseModel):
    count: int = Field(default=20, ge=1, le=100)
    amount_paise: int = Field(default=10_000, gt=0, le=100_000_000)
    success_rate: int = Field(default=90, ge=0, le=100)
    routing_strategy: str = Field(default="balanced", pattern="^(balanced|reliability|speed|cost)$")
    method: str = Field(default="UPI", pattern="^(UPI|Card|Net Banking|Wallet)$")
    customer_prefix: str = Field(default="Traffic Test", min_length=1, max_length=60)


@router.post("/traffic-simulator/run")
def legacy_run(body: LegacySimIn, session: Session = Depends(get_session), p: Principal = Depends(require("simulator:run"))):
    """v1 contract. `success_rate` is mapped to the share of payments that receive a bank decline scenario."""
    mix = {"NONE": float(body.success_rate)}
    if body.success_rate < 100:
        mix["DECLINE_BANK"] = float(100 - body.success_rate)
    try:
        out = traffic_sim.run_simulation({"count": body.count, "concurrency": 8, "amount_paise": body.amount_paise, "routing_strategy": body.routing_strategy,
                                          "methods": [body.method], "scenario_mix": mix}, actor=p.email)
    except traffic_sim.SimulationRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    run = session.get(TrafficSimulationRun, out["run_id"])
    run.success_rate_target = body.success_rate
    rep = out["report"]
    record_audit(session, "SIMULATION_RUN", "simulation", str(run.id), {"count": rep["total"], "legacy": True}, actor=p.email, role=p.role)
    return {"run_id": run.id, "created_at": run.created_at, "requested": body.count, "completed": rep["total"], "successful": rep["succeeded"],
            "failed": rep["failed"], "errors": rep["total"] - rep["succeeded"] - rep["failed"], "target_success_rate": body.success_rate,
            "observed_success_rate": round(rep["success_rate"], 1), "routing_strategy": body.routing_strategy, "results": (run.results or [])[:100]}


@router.get("/traffic-simulator/runs")
def legacy_runs(limit: int = 10, session: Session = Depends(get_session), _: Principal = Depends(require("payments:read"))):
    rows = session.scalars(select(TrafficSimulationRun).order_by(TrafficSimulationRun.created_at.desc()).limit(clamp_limit(limit, 50))).all()
    return [{k: getattr(r, k) for k in ("id", "requested_count", "completed_count", "successful_count", "failed_count", "amount_paise",
                                        "success_rate_target", "routing_strategy", "created_at")} for r in rows]
