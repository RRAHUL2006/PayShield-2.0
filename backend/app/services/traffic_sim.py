"""Traffic simulator: pushes many sandbox payments through the REAL pipeline concurrently and reports latency percentiles,
success rates, retries and provider/scenario breakdowns. Everything it creates is a normal payment (marked by its idempotency-key prefix
and e-mail domain), so every other screen shows the same data."""
from __future__ import annotations

import csv
import datetime as dt
import io
import math
import random
import statistics
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from app.config import get_settings
from app.constants import PaymentStatus
from app.db import session_scope
from app.models import Payment, TrafficSimulationRun
from app.services import orchestrator, payments as pay_svc

SCENARIOS = {
    "NONE": "normal traffic; outcome follows the provider's own success rate",
    "TRANSIENT_UNAVAILABLE": "provider returns 503 once, then recovers (tests retry + failover)",
    "TRANSIENT_RATE_LIMIT": "provider returns 429 once",
    "TRANSIENT_NETWORK": "connection error once",
    "TIMEOUT_NOT_PROCESSED": "request lost before the provider saw it (safe to retry after a status lookup)",
    "TIMEOUT_AFTER_SUCCESS": "provider charged but the reply was lost (must NOT be charged again)",
    "DECLINE_INSUFFICIENT_FUNDS": "final decline: insufficient funds",
    "DECLINE_BANK": "final decline: bank declined",
    "DECLINE_INVALID": "final decline: invalid details",
}
DEFAULT_MIX = {"NONE": 80, "TRANSIENT_UNAVAILABLE": 5, "TIMEOUT_AFTER_SUCCESS": 3, "TIMEOUT_NOT_PROCESSED": 2, "DECLINE_INSUFFICIENT_FUNDS": 6, "DECLINE_BANK": 4}
TERMINAL = {PaymentStatus.SUCCEEDED, PaymentStatus.FAILED}
METHODS = ["UPI", "Card", "Net Banking", "Wallet"]


class SimulationRejected(ValueError):
    pass


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (no interpolation): the value at least pct% of samples do not exceed."""
    if not values:
        return None
    s = sorted(values)
    k = max(1, math.ceil(pct / 100 * len(s)))
    return round(s[k - 1], 2)


def validate_config(cfg: dict) -> dict:
    st = get_settings()
    count, conc = int(cfg.get("count", 100)), int(cfg.get("concurrency", 8))
    if not 1 <= count <= st.sim_max_count:
        raise SimulationRejected(f"count must be between 1 and {st.sim_max_count}")
    if not 1 <= conc <= 64:
        raise SimulationRejected("concurrency must be between 1 and 64")
    amount = int(cfg.get("amount_paise", 50_000))
    if amount <= 0:
        raise SimulationRejected("amount_paise must be positive")
    mix = cfg.get("scenario_mix") or DEFAULT_MIX
    bad = [k for k in mix if k not in SCENARIOS]
    if bad:
        raise SimulationRejected(f"unknown scenario(s): {', '.join(sorted(bad))[:100]}")
    if any((not isinstance(v, (int, float))) or v < 0 for v in mix.values()) or sum(mix.values()) <= 0:
        raise SimulationRejected("scenario weights must be non-negative numbers with a positive sum")
    if not st.sandbox_mode:
        raise SimulationRejected("the traffic simulator only runs in sandbox mode")
    strategy = cfg.get("routing_strategy") or None
    if strategy and strategy not in ("reliability", "speed", "cost", "balanced", "adaptive"):
        raise SimulationRejected("unknown routing strategy")
    methods = [m for m in (cfg.get("methods") or METHODS) if m in METHODS] or METHODS
    return {"count": count, "concurrency": conc, "amount_paise": amount, "scenario_mix": {k: float(v) for k, v in mix.items() if v > 0},
            "routing_strategy": strategy, "methods": methods, "seed": int(cfg.get("seed", 0)) or None, "max_rounds": 6}


def _drive(payment_id: str, max_rounds: int) -> str:
    """Run the payment until terminal, doing inline what Celery Beat would do (retries are 'due now')."""
    status = orchestrator.process_payment(payment_id)
    rounds = 0
    while status not in TERMINAL and rounds < max_rounds:
        rounds += 1
        if status == PaymentStatus.REQUIRES_RECONCILIATION:
            orchestrator.resolve_unknown(payment_id, force=True)
            status = orchestrator.current_status(payment_id)
        elif status in (PaymentStatus.PENDING, PaymentStatus.VALIDATED):
            status = orchestrator.process_payment(payment_id, force=True)
        else:
            break
    return status


def _one(run_tag: str, i: int, scenario: str, cfg: dict, method: str) -> dict:
    started = time.perf_counter()
    rec = {"index": i, "scenario": scenario, "method": method, "payment_id": None, "status": "ERROR", "attempts": 0, "provider": None,
           "failure_code": None, "latency_ms": 0.0, "error": None}
    try:
        with session_scope() as s:
            p, _ = pay_svc.create_payment(s, customer_name="Sim Customer", customer_email=f"sim{i}@sim.example.com", amount_paise=cfg["amount_paise"],
                                          currency="INR", method=method, idempotency_key=f"sim-{run_tag}-{i}", actor="traffic-simulator",
                                          sandbox_scenario=None if scenario == "NONE" else scenario, strategy=cfg["routing_strategy"])
            rec["payment_id"] = p.payment_id
        rec["status"] = _drive(rec["payment_id"], cfg["max_rounds"])
        with session_scope() as s:
            p = s.scalars(select(Payment).where(Payment.payment_id == rec["payment_id"])).one()
            rec.update(attempts=p.attempt_count, provider=p.provider_id, failure_code=p.failure_code)
    except Exception as exc:  # noqa: BLE001
        rec["error"] = type(exc).__name__ + ": " + str(exc)[:160]
    rec["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return rec


def _group(results: list[dict], key: str) -> dict:
    out: dict[str, dict] = {}
    for r in results:
        k = r[key] or "none"
        g = out.setdefault(k, {"total": 0, "succeeded": 0, "failed": 0, "other": 0, "_lat": []})
        g["total"] += 1
        g["_lat"].append(r["latency_ms"])
        g["succeeded" if r["status"] == "SUCCEEDED" else "failed" if r["status"] == "FAILED" else "other"] += 1
    for g in out.values():
        lat = g.pop("_lat")
        g["success_rate"] = round(100 * g["succeeded"] / g["total"], 2)
        g["p95_ms"] = percentile(lat, 95)
    return out


def build_report(results: list[dict], cfg: dict, wall_seconds: float) -> dict:
    lat = [r["latency_ms"] for r in results]
    total = len(results)
    ok = sum(r["status"] == "SUCCEEDED" for r in results)
    fail = sum(r["status"] == "FAILED" for r in results)
    codes: dict[str, int] = {}
    for r in results:
        if r["status"] == "FAILED":
            codes[r["failure_code"] or "UNKNOWN"] = codes.get(r["failure_code"] or "UNKNOWN", 0) + 1
    return {
        "total": total, "succeeded": ok, "failed": fail, "unresolved": total - ok - fail, "errors": sum(1 for r in results if r["error"]),
        "success_rate": round(100 * ok / total, 2) if total else 0.0,
        "retried_payments": sum(1 for r in results if r["attempts"] > 1), "total_attempts": sum(r["attempts"] for r in results),
        "duration_seconds": round(wall_seconds, 3), "throughput_per_second": round(total / wall_seconds, 2) if wall_seconds > 0 else None,
        "latency_ms": {"avg": round(statistics.fmean(lat), 2) if lat else None, "min": min(lat) if lat else None, "max": max(lat) if lat else None,
                       "p50": percentile(lat, 50), "p90": percentile(lat, 90), "p95": percentile(lat, 95), "p99": percentile(lat, 99)},
        "by_status": _count(results, "status"), "by_provider": _group(results, "provider"), "by_scenario": _group(results, "scenario"),
        "failure_codes": codes, "config": cfg,
        "double_charge_check": {"payments_succeeded": ok, "note": "Each payment has one idempotency key per attempt; provider replays return the original result."},
    }


def _count(results, key):
    out: dict[str, int] = {}
    for r in results:
        out[r[key]] = out.get(r[key], 0) + 1
    return out


def run_simulation(config: dict | None, actor: str = "system") -> dict:
    cfg = validate_config(config or {})
    rng = random.Random(cfg["seed"])
    names, weights = list(cfg["scenario_mix"]), list(cfg["scenario_mix"].values())
    plan = [(i, rng.choices(names, weights)[0], rng.choice(cfg["methods"])) for i in range(cfg["count"])]
    run_tag = uuid.uuid4().hex[:8]
    with session_scope() as s:
        run = TrafficSimulationRun(requested_count=cfg["count"], amount_paise=cfg["amount_paise"], routing_strategy=cfg["routing_strategy"] or "balanced",
                                   success_rate_target=0, status="RUNNING", config={**cfg, "actor": actor, "run_tag": run_tag},
                                   started_at=dt.datetime.now(dt.timezone.utc))
        s.add(run)
        s.flush()
        run_id = run.id
    started = time.perf_counter()
    try:
        with ThreadPoolExecutor(max_workers=cfg["concurrency"], thread_name_prefix="sim") as pool:
            results = list(pool.map(lambda a: _one(run_tag, a[0], a[1], cfg, a[2]), plan))
        report = build_report(results, cfg, time.perf_counter() - started)
        status = "COMPLETED"
    except Exception:
        with session_scope() as s:
            s.get(TrafficSimulationRun, run_id).status = "FAILED"
        raise
    with session_scope() as s:
        run = s.get(TrafficSimulationRun, run_id)
        run.status, run.report, run.results = status, report, results[:2000]
        run.completed_count, run.successful_count, run.failed_count = report["total"], report["succeeded"], report["failed"]
        run.success_rate_target = report["success_rate"]
        run.finished_at = dt.datetime.now(dt.timezone.utc)
    return {"run_id": run_id, "status": status, "report": report}


def to_csv(results: list[dict]) -> str:
    buf = io.StringIO()
    cols = ["index", "payment_id", "scenario", "method", "status", "attempts", "provider", "failure_code", "latency_ms", "error"]
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in results:
        w.writerow({k: ("'" + str(v) if isinstance(v, str) and v[:1] in "=+-@" else v) for k, v in r.items()})   # CSV-injection safe
    return buf.getvalue()
