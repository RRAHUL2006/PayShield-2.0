"""Dashboard analytics computed by SQL aggregation over real data (no hard-coded numbers)."""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


def summary(session: Session) -> dict:
    """v1-compatible keys (`successful_payments`, ...) plus v2 additions."""
    row = session.execute(text(
        """SELECT COUNT(*) AS total_transactions,
           COUNT(*) FILTER (WHERE status IN ('SUCCEEDED','REFUND_PENDING','PARTIALLY_REFUNDED','REFUNDED') AND provider_reference IS NOT NULL) AS captured_payments,
           COUNT(*) FILTER (WHERE status='SUCCEEDED') AS successful_payments,
           COUNT(*) FILTER (WHERE status='FAILED') AS failed_payments,
           COUNT(*) FILTER (WHERE status IN ('PENDING','PROCESSING','VALIDATED','CREATED')) AS pending_payments,
           COUNT(*) FILTER (WHERE status='REQUIRES_RECONCILIATION') AS requires_reconciliation_payments,
           COUNT(*) FILTER (WHERE status IN ('REFUNDED')) AS refunded_payments,
           COUNT(*) FILTER (WHERE status='PARTIALLY_REFUNDED') AS partially_refunded_payments,
           COALESCE(SUM(amount_paise) FILTER (WHERE status IN ('SUCCEEDED','REFUND_PENDING','PARTIALLY_REFUNDED','REFUNDED')),0) AS successful_volume_paise,
           COALESCE(SUM(refunded_paise),0) AS refunded_volume_paise,
           COALESCE(SUM(amount_paise) FILTER (WHERE status='REQUIRES_RECONCILIATION'),0) AS unresolved_volume_paise
           FROM payments""")).mappings().one()
    methods = [dict(r._mapping) for r in session.execute(text("SELECT method, COUNT(*) AS count FROM payments GROUP BY method ORDER BY count DESC"))]
    daily = [dict(r._mapping) for r in session.execute(text(
        """SELECT TO_CHAR(day, 'DD Mon') AS day,
           COALESCE(SUM(amount_paise) FILTER (WHERE p.status IN ('SUCCEEDED','REFUND_PENDING','PARTIALLY_REFUNDED','REFUNDED')),0) AS volume_paise,
           COUNT(*) FILTER (WHERE p.status IN ('SUCCEEDED','REFUND_PENDING','PARTIALLY_REFUNDED','REFUNDED')) AS successful,
           COUNT(*) FILTER (WHERE p.status='FAILED') AS failed
           FROM (SELECT generate_series(CURRENT_DATE - INTERVAL '6 days', CURRENT_DATE, INTERVAL '1 day')::date AS day) days
           LEFT JOIN payments p ON p.created_at::date = days.day GROUP BY day ORDER BY day"""))]
    failure_categories = [dict(r._mapping) for r in session.execute(text("SELECT category, COUNT(*) AS count FROM failure_reasons GROUP BY category ORDER BY count DESC"))]
    ops = session.execute(text(
        """SELECT (SELECT COUNT(*) FROM reconciliation_cases WHERE status IN ('OPEN','ESCALATED')) AS open_reconciliation_cases,
                  (SELECT COUNT(*) FROM approval_requests WHERE status='PENDING') AS pending_approvals,
                  (SELECT COUNT(*) FROM dead_letter_queue WHERE status='OPEN') AS unresolved_dead_letters,
                  (SELECT COUNT(*) FROM outbox_events WHERE status IN ('PENDING','PROCESSING')) AS outbox_backlog,
                  (SELECT COUNT(*) FROM webhook_deliveries WHERE status IN ('PENDING','RETRY','PROCESSING')) AS webhook_backlog,
                  (SELECT COUNT(*) FROM circuit_breaker_states WHERE state <> 'CLOSED') AS open_circuits""")).mappings().one()
    denom = row["captured_payments"] + row["failed_payments"]
    return {**dict(row), **dict(ops), "success_rate": round(row["captured_payments"] / denom * 100, 1) if denom else 0,
            "methods": methods, "daily": daily, "failure_categories": failure_categories}


def provider_performance(session: Session) -> list[dict]:
    rows = session.execute(text(
        """SELECT pr.provider_id, pr.name, pr.enabled, pr.cost_paise,
             COUNT(a.id) FILTER (WHERE a.finished_at IS NOT NULL) AS attempts,
             COUNT(a.id) FILTER (WHERE a.status='SUCCEEDED') AS succeeded,
             COUNT(a.id) FILTER (WHERE a.status='UNKNOWN') AS unknown_outcomes,
             COUNT(a.id) FILTER (WHERE a.status='FAILED' AND a.failure_category IN
                 ('TEMPORARY_NETWORK','PROVIDER_TIMEOUT','PROVIDER_UNAVAILABLE','RATE_LIMITED')) AS infrastructure_failures,
             ROUND(AVG(a.latency_ms) FILTER (WHERE a.latency_ms IS NOT NULL)::numeric, 1) AS avg_latency_ms,
             ROUND((PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY a.latency_ms) FILTER (WHERE a.latency_ms IS NOT NULL))::numeric, 1) AS p95_latency_ms
           FROM providers pr LEFT JOIN payment_attempts a ON a.provider_id = pr.provider_id GROUP BY pr.provider_id ORDER BY pr.provider_id"""))
    out = []
    for r in rows:
        d = dict(r._mapping)
        d["success_rate"] = round(d["succeeded"] * 100 / d["attempts"], 1) if d["attempts"] else None
        for k in ("avg_latency_ms", "p95_latency_ms"):
            d[k] = float(d[k]) if d[k] is not None else None
        out.append(d)
    return out
