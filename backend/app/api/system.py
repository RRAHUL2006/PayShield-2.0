from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text

from app.config import get_settings
from app.db import session_scope
from app.engine import get_engine
from app.providers import get_registry

router = APIRouter(tags=["system"])
START = time.time()


def _checks() -> dict:
    checks: dict[str, str] = {}
    try:
        with session_scope() as s:
            s.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception:  # noqa: BLE001
        checks["postgres"] = "error"
    try:
        from redis import Redis
        Redis.from_url(get_settings().redis_url, socket_connect_timeout=0.5, socket_timeout=0.5).ping()
        checks["redis"] = "ok"
    except Exception:  # noqa: BLE001
        checks["redis"] = "error"
    try:
        ok, _ = get_engine().validate_payment(100, "INR", "UPI")
        checks["cpp_engine"] = "ok" if ok else "error"
    except Exception:  # noqa: BLE001
        checks["cpp_engine"] = "error"
    return checks


@router.get("/health")
def health(response: Response):
    checks = _checks()
    providers: dict[str, str] = {}
    try:
        reg = get_registry()
        for pid in ("alpha", "beta", "gamma"):
            try:
                reg.get(pid).health(timeout=0.8)
                providers[pid] = "ok"
            except Exception:  # noqa: BLE001
                providers[pid] = "unreachable"
    except Exception:  # noqa: BLE001
        pass
    healthy = all(v == "ok" for v in checks.values())
    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "degraded", "services": checks, "providers": providers,
            "uptime_seconds": int(time.time() - START), "version": "2.0.0"}


@router.get("/ready")
def ready(response: Response):
    checks = _checks()
    ok = checks["postgres"] == "ok" and checks["cpp_engine"] == "ok"
    if not ok:
        response.status_code = 503
    return {"ready": ok, "services": checks}


@router.get("/metrics", include_in_schema=False)
def metrics():
    """Prometheus text format, computed from the database on each scrape (low volume, always consistent)."""
    lines = ["# HELP payshield_payments_total Payments by status", "# TYPE payshield_payments_total gauge"]
    try:
        with session_scope() as s:
            for status, n in s.execute(text("SELECT status, COUNT(*) FROM payments GROUP BY status")):
                lines.append(f'payshield_payments_total{{status="{status}"}} {n}')
            lines += ["# TYPE payshield_outbox_events gauge"]
            for status, n in s.execute(text("SELECT status, COUNT(*) FROM outbox_events GROUP BY status")):
                lines.append(f'payshield_outbox_events{{status="{status}"}} {n}')
            lines += ["# TYPE payshield_circuit_open gauge"]
            for pid, state in s.execute(text("SELECT provider_id, state FROM circuit_breaker_states")):
                lines.append(f'payshield_circuit_open{{provider="{pid}"}} {0 if state == "CLOSED" else 1}')
            open_dlq = s.execute(text("SELECT COUNT(*) FROM dead_letter_queue WHERE status = 'OPEN'")).scalar()
            open_cases = s.execute(text("SELECT COUNT(*) FROM reconciliation_cases WHERE status IN ('OPEN','ESCALATED')")).scalar()
            lines += ["# TYPE payshield_open_dead_letters gauge", f"payshield_open_dead_letters {open_dlq}",
                      "# TYPE payshield_open_reconciliation_cases gauge", f"payshield_open_reconciliation_cases {open_cases}"]
    except Exception:  # noqa: BLE001
        lines.append("payshield_metrics_error 1")
    lines.append(f"payshield_uptime_seconds {int(time.time() - START)}")
    return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
