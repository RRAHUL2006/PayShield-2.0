import pytest

from app.constants import PaymentStatus as S
from app.db import session_scope
from app.services import analytics, orchestrator, refunds, risk
from tests.conftest import make_payment


@pytest.mark.parametrize("amount,fails,recent,expected", [
    (100, 0, 1, (0, "LOW")), (5_000_000, 0, 1, (20, "LOW")), (10_000_000, 0, 1, (35, "MEDIUM")),
    (10_000_000, 3, 5, (90, "HIGH")), (100, 1, 3, (22, "LOW")), (10_000_000, 1, 3, (57, "MEDIUM")), (10_000_000, 3, 3, (77, "HIGH")),
    (10_000_000, 5, 9, (90, "HIGH")),
])
def test_risk_score_thresholds(amount, fails, recent, expected):
    score, level, reasons = risk.calculate_risk(amount, fails, recent)
    assert (score, level) == expected and (score == 0) == (not reasons)


def test_assess_recent_persists_and_is_idempotent(sims):
    for _ in range(3):
        make_payment(email="same@x.com")
    make_payment(amount=10_000_000, email="rich@x.com")
    with session_scope() as s:
        assert risk.assess_recent(s) == 4
        assert risk.assess_recent(s) == 4
        rows = risk.list_assessments(s)
    assert len(rows) == 4 and rows[0]["payment_id"] and rows == sorted(rows, key=lambda r: -r["score"])
    assert next(r for r in rows if r["customer_email"] == "rich@x.com")["score"] == 35


def test_analytics_summary_reflects_real_data(sims):
    ok = make_payment()
    orchestrator.process_payment(ok, force=True)
    bad = make_payment(scenario="DECLINE_BANK")
    orchestrator.process_payment(bad, force=True)
    make_payment()                                                        # left VALIDATED (pending)
    with session_scope() as s:
        r, ap, _ = refunds.request_refund(s, ok, 2500, reason="x", requested_by="op@x")
    with session_scope() as s:
        from app.services import approvals
        approvals.decide(s, ap.request_id, approve=True, reviewer_id=None, reviewer_email="b@x", reviewer_role="APPROVER")
    refunds.execute_refund(r.refund_id)
    with session_scope() as s:
        out = analytics.summary(s)
        perf = analytics.provider_performance(s)
    assert out["total_transactions"] == 3 and out["failed_payments"] == 1 and out["pending_payments"] == 1
    assert out["partially_refunded_payments"] == 1 and out["refunded_volume_paise"] == 2500 and out["successful_volume_paise"] == 10_000
    assert out["success_rate"] == 50.0 and len(out["daily"]) == 7 and out["failure_categories"][0]["count"] == 1
    assert out["pending_approvals"] == 0 and out["open_reconciliation_cases"] == 0
    assert {p["provider_id"] for p in perf} == {"alpha", "beta", "gamma"} and sum(p["attempts"] for p in perf) == 2
