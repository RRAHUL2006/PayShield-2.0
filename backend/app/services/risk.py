"""Deterministic risk scoring (port of v1; thresholds unchanged). No ML or LLM: the score is explainable line by line."""
from __future__ import annotations

import datetime as dt

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import Payment, PaymentEvent, RiskAssessment
from app.services import events
from app.services.audit import record_audit


def calculate_risk(amount_paise: int, failed_attempts: int, recent_count: int) -> tuple[int, str, list[str]]:
    score, reasons = 0, []
    if amount_paise >= 10_000_000:
        score += 35
        reasons.append("High transaction amount (₹100,000 or more)")
    elif amount_paise >= 5_000_000:
        score += 20
        reasons.append("Elevated transaction amount (₹50,000 or more)")
    if failed_attempts >= 3:
        score += 30
        reasons.append("Three or more failed payment attempts")
    elif failed_attempts >= 1:
        score += 10
        reasons.append("At least one failed payment attempt")
    if recent_count >= 5:
        score += 25
        reasons.append("Five or more payments created by this customer in the last hour")
    elif recent_count >= 3:
        score += 12
        reasons.append("Multiple payments created by this customer in the last hour")
    score = min(score, 100)
    level = "HIGH" if score >= 60 else "MEDIUM" if score >= 30 else "LOW"
    return score, level, reasons


def assess_recent(session: Session, actor: str = "system", limit: int = 500) -> int:
    now = events.utcnow()
    payments = session.scalars(select(Payment).order_by(Payment.created_at.desc()).limit(limit)).all()
    for p in payments:
        failures = session.scalar(select(func.count()).select_from(PaymentEvent).where(
            PaymentEvent.payment_id == p.payment_id, PaymentEvent.new_status == "FAILED")) or 0
        recent = session.scalar(select(func.count()).select_from(Payment).where(
            Payment.customer_email == p.customer_email, Payment.created_at >= now - dt.timedelta(hours=1))) or 0
        score, level, reasons = calculate_risk(p.amount_paise, failures, recent)
        session.execute(pg_insert(RiskAssessment).values(payment_id=p.payment_id, score=score, level=level, reasons=reasons, assessed_at=now)
                        .on_conflict_do_update(index_elements=["payment_id"], set_={"score": score, "level": level, "reasons": reasons, "assessed_at": now}))
    record_audit(session, "RISK_ASSESSMENT_COMPLETED", "risk_assessment", None, {"payments_assessed": len(payments)}, actor=actor)
    return len(payments)


def list_assessments(session: Session, limit: int = 200) -> list[dict]:
    rows = session.execute(text(
        """SELECT r.payment_id, r.score, r.level, r.reasons, r.assessed_at, p.amount_paise, p.customer_name, p.customer_email, p.status
           FROM risk_assessments r JOIN payments p USING(payment_id) ORDER BY r.score DESC, r.assessed_at DESC LIMIT :n"""), {"n": limit})
    return [dict(r._mapping) for r in rows]
