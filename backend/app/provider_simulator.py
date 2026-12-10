"""HTTP wrapper around SimProvider: one process per simulated provider (alpha / beta / gamma).

v1 contract preserved: GET /health, GET /profile, POST /charges, GET /charges/{payment_id}.
v2 adds: idempotency keys, refunds, statement listing and sandbox admin controls.
"""
from __future__ import annotations

import asyncio
import os

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from app.provider_sim_core import SimConnectionError, SimError, SimProvider, SimTimeout

PROVIDER_ID = os.getenv("PROVIDER_ID", "alpha")
LATENCY_SCALE = float(os.getenv("LATENCY_SCALE", "1.0"))
sim = SimProvider(
    provider_id=PROVIDER_ID, name=os.getenv("PROVIDER_NAME", "Provider Alpha"),
    success_rate=float(os.getenv("SUCCESS_RATE", "98")), base_latency_ms=int(os.getenv("BASE_LATENCY_MS", "250")),
    cost_paise=int(os.getenv("COST_PAISE", "150")), seed=int(os.environ["SIM_SEED"]) if "SIM_SEED" in os.environ else None)

app = FastAPI(title=f"PayShield {sim.name} Simulator", version="2.0.0")


class ChargeRequest(BaseModel):
    payment_id: str = Field(min_length=1, max_length=40)
    idempotency_key: str | None = Field(default=None, max_length=160)
    amount_paise: int = Field(default=1, gt=0)
    currency: str = "INR"
    method: str = "UPI"
    outcome: str | None = Field(default=None, pattern="^(SUCCESS|FAILED)$")   # v1 sandbox contract
    delay_ms: int = Field(default=0, ge=0, le=15000)                            # v1 sandbox contract
    failure_code: str | None = Field(default=None, max_length=80)
    scenario: str | None = Field(default=None, max_length=40)


class RefundRequest(BaseModel):
    refund_key: str = Field(min_length=1, max_length=160)
    payment_id: str
    amount_paise: int = Field(gt=0)
    scenario: str | None = None


class AdminConfig(BaseModel):
    unavailable: bool | None = None
    rate_limited: bool | None = None
    lookup_down: bool | None = None
    success_rate: float | None = None
    base_latency_ms: int | None = None
    cost_paise: int | None = None


@app.get("/health")
def health():
    if sim.unavailable:
        raise HTTPException(status_code=503, detail="provider unavailable")
    return {"status": "ok", "service": "mock-payment-provider", "provider_id": PROVIDER_ID}


@app.get("/profile")
def profile():
    return sim.profile()


@app.post("/charges")
async def create_charge(payload: ChargeRequest, idempotency_key: str | None = Header(default=None)):
    req = payload.model_dump()
    req["idempotency_key"] = payload.idempotency_key or idempotency_key or payload.payment_id
    try:
        result = await asyncio.to_thread(sim.charge, req)
    except SimTimeout:
        await asyncio.sleep(30)                         # the client's read timeout fires first
        raise HTTPException(status_code=504, detail={"code": "TIMEOUT"})
    except SimConnectionError:
        raise HTTPException(status_code=503, detail={"code": "PROVIDER_UNAVAILABLE"})
    except SimError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "detail": exc.detail})
    delay = payload.delay_ms or result["observed_latency_ms"] * LATENCY_SCALE
    await asyncio.sleep(delay / 1000)
    return result


@app.get("/charges/{payment_id}")
def get_charge(payment_id: str):
    try:
        rec = sim.lookup(payment_id)
    except SimError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code})
    if rec is None:
        raise HTTPException(status_code=404, detail="Provider has no record for this payment")
    return {**rec, "status_lookup": True}


@app.post("/refunds")
async def create_refund(payload: RefundRequest):
    try:
        return await asyncio.to_thread(sim.refund, payload.model_dump())
    except SimTimeout:
        await asyncio.sleep(30)
        raise HTTPException(status_code=504, detail={"code": "TIMEOUT"})
    except SimError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "detail": exc.detail})


@app.get("/refunds/{refund_key}")
def get_refund(refund_key: str):
    try:
        rec = sim.lookup_refund(refund_key)
    except SimError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code})
    if rec is None:
        raise HTTPException(status_code=404, detail="no such refund")
    return rec


@app.get("/transactions")
def transactions():
    try:
        return {"provider_id": PROVIDER_ID, "transactions": sim.list_transactions()}
    except SimError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code})


# ── sandbox admin (never expose publicly) ──
@app.post("/admin/config")
def admin_config(cfg: AdminConfig):
    return sim.configure(**cfg.model_dump(exclude_none=True))


@app.post("/admin/tamper/{payment_id}")
def admin_tamper(payment_id: str, changes: dict):
    rec = sim.tamper(payment_id, **changes)
    if rec is None:
        raise HTTPException(status_code=404, detail="unknown payment")
    return rec


@app.post("/admin/inject")
def admin_inject(record: dict):
    return sim.inject(record)


@app.post("/admin/reset")
def admin_reset():
    sim.reset()
    return {"status": "reset"}
